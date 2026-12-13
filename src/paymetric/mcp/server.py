"""MCP server over stdio JSON-RPC 2.0.

Deliberately dependency-free: MCP over stdio is newline-delimited JSON-RPC, and
re-implementing the four methods here (``initialize``, ``notifications/initialized``,
``tools/list``, ``tools/call``) keeps the transport inspectable and testable by
piping a request into a subprocess — which is exactly what
``tests/test_mcp_server.py`` does.

Tools exposed (the same three things an analyst asks an agent for):

* ``query_metric(name, dims, time_range)``  — one number, optionally grouped
* ``drilldown(metric, dim, filters)``       — one metric broken down by one dim
* ``get_lineage(node)``                     — upstream/downstream + column edges

Every tool answers with ``{"content": [{"type": "text", "text": "<json>"}],
"isError": false}`` per the MCP spec, and errors come back as ``isError: true``
with the reason in the text instead of a transport-level failure, so a client
never has to guess.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from typing import Any, Callable, TextIO

from ..lineage.graph import LineageGraph, build_graph
from ..semantic.compiler import MetricCompiler, TimeWindow
from ..config import get_settings
from ..semantic.registry import MetricRegistry, load_registry

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "paymetric"
SERVER_VERSION = "0.4.0"


def _text(payload: Any) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}],
        "isError": False,
    }


def _error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


class PaymetricMCP:
    def __init__(
        self,
        warehouse: Any,
        registry: MetricRegistry,
        lineage: LineageGraph | None = None,
    ) -> None:
        self.warehouse = warehouse
        self.registry = registry
        self.compiler = MetricCompiler()
        self.settings = get_settings()
        self._lineage = lineage
        self._kb: Any = None
        self._kb_tried = False
        self.tools: dict[str, tuple[dict[str, Any], Callable[[dict[str, Any]], dict[str, Any]]]] = {
            "query_metric": (
                {
                    "name": "query_metric",
                    "description": "Query one registered metric, optionally grouped by dimensions over a date range.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "metric name, e.g. pay_success_rate"},
                            "dims": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "dimensions to group by (must be in the metric grain)",
                            },
                            "time_range": {
                                "type": "object",
                                "properties": {"start": {"type": "string"}, "end": {"type": "string"}},
                                "required": ["start", "end"],
                            },
                        },
                        "required": ["name"],
                    },
                },
                self._tool_query_metric,
            ),
            "drilldown": (
                {
                    "name": "drilldown",
                    "description": "Break one metric down by a single dimension, optionally filtered.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "metric": {"type": "string"},
                            "dim": {"type": "string"},
                            "filters": {"type": "array", "items": {"type": "string"}},
                            "time_range": {
                                "type": "object",
                                "properties": {"start": {"type": "string"}, "end": {"type": "string"}},
                            },
                            "limit": {"type": "integer"},
                        },
                        "required": ["metric", "dim"],
                    },
                },
                self._tool_drilldown,
            ),
            "get_lineage": (
                {
                    "name": "get_lineage",
                    "description": "Return upstream/downstream tables and column lineage for a node (table, view or metric:<name>).",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"node": {"type": "string"}},
                        "required": ["node"],
                    },
                },
                self._tool_get_lineage,
            ),
            "search_knowledge": (
                {
                    "name": "search_knowledge",
                    "description": "Search the business knowledge base (definitions, market notes, runbooks) and return cited chunks.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "k": {"type": "integer", "minimum": 1, "maximum": 20},
                            "method": {
                                "type": "string",
                                "enum": ["sparse", "dense", "hybrid"],
                                "description": "retrieval method; defaults to the configured one",
                            },
                        },
                        "required": ["query"],
                    },
                },
                self._tool_search_knowledge,
            ),
        }

    # -- helpers ---------------------------------------------------------
    def kb_retriever(self):
        """Lazily built knowledge retriever; ``None`` when the KB was never ingested."""
        if self._kb is None and not self._kb_tried:
            self._kb_tried = True
            try:
                from ..knowledge.retriever import build_retriever
                from ..knowledge.store import KnowledgeStore

                if KnowledgeStore(self.warehouse).stats()["chunks"] > 0:
                    self._kb = build_retriever(self.warehouse, requested_backend=None,
                                               top_k=self.settings.rag_top_k)
            except Exception:  # noqa: BLE001
                self._kb = None
        return self._kb

    @property
    def lineage(self) -> LineageGraph:
        if self._lineage is None:
            self._lineage = build_graph(metrics=self.registry.all())
        return self._lineage

    def _window(self, spec: dict[str, Any] | None) -> TimeWindow:
        if not spec or not spec.get("start") or not spec.get("end"):
            anchor = self.warehouse.scalar("SELECT MAX(event_date) FROM dwd_payment_attempt")
            end = str(anchor)[:10] if anchor else date.today().isoformat()
            start = date.fromisoformat(end).fromordinal(date.fromisoformat(end).toordinal() - 6).isoformat()
            return TimeWindow.of(start, end)
        return TimeWindow.of(spec["start"], spec["end"])

    # -- tools -----------------------------------------------------------
    def _tool_query_metric(self, args: dict[str, Any]) -> dict[str, Any]:
        name = args.get("name")
        if not name:
            return _error("missing argument: name")
        try:
            metric = self.registry.get(name)
        except KeyError as exc:
            return _error(str(exc))
        dims = list(args.get("dims") or [])
        window = self._window(args.get("time_range"))
        try:
            compiled = self.compiler.compile(metric, dims=dims, window=window)
        except ValueError as exc:
            return _error(str(exc))
        try:
            qr = self.warehouse.query(compiled.sql, compiled.params)
        except Exception as exc:  # noqa: BLE001
            return _error(f"execution failed: {type(exc).__name__}: {exc}")
        return _text(
            {
                "metric": metric.metric,
                "title": metric.title,
                "dims": dims,
                "window": window.as_dict(),
                "columns": qr.columns,
                "rows": [list(r) for r in qr.rows],
                "row_count": qr.row_count,
                "sql": compiled.sql,
            }
        )

    def _tool_drilldown(self, args: dict[str, Any]) -> dict[str, Any]:
        name = args.get("metric")
        dim = args.get("dim")
        if not name or not dim:
            return _error("missing argument: metric/dim")
        try:
            metric = self.registry.get(name)
        except KeyError as exc:
            return _error(str(exc))
        filters = list(args.get("filters") or [])
        window = self._window(args.get("time_range"))
        limit = int(args.get("limit") or 20)
        try:
            compiled = self.compiler.compile(
                metric, dims=[dim], window=window, extra_filters=filters, limit=limit
            )
        except ValueError as exc:
            return _error(str(exc))
        try:
            qr = self.warehouse.query(compiled.sql, compiled.params)
        except Exception as exc:  # noqa: BLE001
            return _error(f"execution failed: {type(exc).__name__}: {exc}")
        return _text(
            {
                "metric": metric.metric,
                "dim": dim,
                "filters": filters,
                "window": window.as_dict(),
                "rows": [list(r) for r in qr.rows],
                "row_count": qr.row_count,
            }
        )

    def _tool_get_lineage(self, args: dict[str, Any]) -> dict[str, Any]:
        node = args.get("node")
        if not node:
            return _error("missing argument: node")
        try:
            resolved = self.lineage.resolve(node)
        except KeyError as exc:
            return _error(str(exc))
        resolved["affected_metrics"] = self.lineage.affected_metrics(node)
        return _text(resolved)

    def _tool_search_knowledge(self, args: dict[str, Any]) -> dict[str, Any]:
        query = args.get("query")
        if not query:
            return _error("missing argument: query")
        k = int(args.get("k") or 5)
        retriever = self.kb_retriever()
        if retriever is None:
            return _error("knowledge base is empty; run `python -m paymetric.cli kb ingest`")
        method = args.get("method") or self.settings.rag_method
        try:
            result = retriever.search(query, k=k, method=method)
        except ValueError as exc:
            return _error(str(exc))
        payload = result.as_dict()
        payload["retriever_backend"] = retriever.backend
        return _text(payload)

    # -- JSON-RPC --------------------------------------------------------
    def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        method = request.get("method")
        rid = request.get("id")
        params = request.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        if method in ("notifications/initialized", "initialized"):
            return None
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"tools": [spec for spec, _ in self.tools.values()]},
            }
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name not in self.tools:
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32602, "message": f"unknown tool: {name}"},
                }
            handler = self.tools[name][1]
            try:
                result = handler(args)
            except Exception as exc:  # noqa: BLE001 - tool errors are content, not transport
                result = _error(f"{type(exc).__name__}: {exc}")
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}
        if rid is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        inp = stdin or sys.stdin
        out = stdout or sys.stdout
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError as exc:
                out.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                      "error": {"code": -32700, "message": f"parse error: {exc}"}}) + "\n")
                out.flush()
                continue
            response = self.handle(request)
            if response is not None:
                out.write(json.dumps(response, ensure_ascii=False, default=str) + "\n")
                out.flush()


def build_server(warehouse: Any, registry: MetricRegistry | None = None) -> PaymetricMCP:
    return PaymetricMCP(warehouse, registry or load_registry())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="paymetric MCP server (stdio JSON-RPC)")
    parser.add_argument("--db", default=None, help="sqlite database file (default: settings)")
    args = parser.parse_args(argv)

    from ..db.session import Warehouse, build_engine
    from ..config import get_settings

    st = get_settings()
    engine = build_engine(f"sqlite:///{args.db}" if args.db else None, settings=st)
    warehouse = Warehouse(engine, settings=st)
    server = build_server(warehouse)
    server.serve()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
