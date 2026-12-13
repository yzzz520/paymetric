"""FastAPI routes.

Thin by design: each endpoint is one call into a module that is tested on its own
(compiler, engine, lineage graph, attribution, evaluator). The layer that HTTP adds
is exactly two things — input validation and error mapping — so a route test
failure localises the defect instead of pointing at the whole stack.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..insight.attribution import attribute
from ..nl2sql.evaluator import Evaluator, render_markdown
from ..semantic.compiler import MetricCompiler, TimeWindow
from ..semantic.registry import MetricRegistry


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    include_rows: bool = True


class QueryResponse(BaseModel):
    question: str
    status: str
    mode: str
    sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    error: str | None = None
    plan: dict[str, Any] | None = None
    timings: dict[str, float] = Field(default_factory=dict)
    stages: list[dict[str, Any]] = Field(default_factory=list)


class MetricQueryRequest(BaseModel):
    metric: str
    dims: list[str] = Field(default_factory=list)
    start: str | None = None
    end: str | None = None
    compare: bool = False


def build_router() -> APIRouter:
    router = APIRouter()

    # -- state accessors -------------------------------------------------
    def deps() -> Any:
        from .app import Deps

        return Deps.current()

    # -- endpoints -------------------------------------------------------
    @router.get("/health")
    def health() -> dict[str, Any]:
        d = deps()
        return {
            "status": "ok",
            "metrics": len(d.registry),
            "anchor": d.anchor().isoformat(),
            "llm_enabled": d.settings.llm_enabled,
        }

    @router.get("/metrics")
    def list_metrics() -> dict[str, Any]:
        d = deps()
        return {
            "count": len(d.registry),
            "metrics": d.registry.catalog(),
            "issues": [i.as_dict() for i in d.registry.validate()],
        }

    @router.post("/query", response_model=QueryResponse)
    def query(req: QueryRequest) -> QueryResponse:
        d = deps()
        result = d.engine().ask(req.question)
        payload = result.as_dict(with_rows=req.include_rows)
        return QueryResponse(
            question=payload["question"],
            status=payload["status"],
            mode=payload["mode"],
            sql=payload["sql"],
            columns=payload["columns"],
            rows=payload.get("rows", []),
            row_count=payload["row_count"],
            error=payload["error"],
            plan=payload["plan"],
            timings=payload["timings"],
            stages=payload["stages"],
        )

    @router.post("/metrics/query")
    def query_metric(req: MetricQueryRequest) -> dict[str, Any]:
        d = deps()
        try:
            metric = d.registry.get(req.metric)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        window = (
            TimeWindow.of(req.start, req.end)
            if req.start and req.end
            else TimeWindow.of(d.anchor().isoformat(), d.anchor().isoformat())
        )
        try:
            compiled = MetricCompiler().compile(
                metric, dims=req.dims, window=window, compare=req.compare
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            qr = d.warehouse.query(compiled.sql, compiled.params)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"{type(exc).__name__}: {exc}") from exc
        return {
            "metric": metric.metric,
            "window": window.as_dict(),
            "columns": qr.columns,
            "rows": [list(r) for r in qr.rows],
            "sql": compiled.sql,
        }

    @router.get("/lineage/{table}")
    def lineage(table: str, depth: int | None = Query(default=None, ge=1, le=10)) -> dict[str, Any]:
        d = deps()
        try:
            payload = d.lineage().resolve(table, depth)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        payload["affected_metrics"] = d.lineage().affected_metrics(table)
        return payload

    @router.get("/insight/attribution")
    def attribution(
        metric: str,
        day: str | None = Query(default=None, alias="date"),
        dims: str = Query(default="country,channel"),
        baseline_days: int = Query(default=7, ge=1, le=60),
    ) -> dict[str, Any]:
        d = deps()
        try:
            m = d.registry.get(metric)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        dim_list = [x.strip() for x in dims.split(",") if x.strip()]
        target = day or d.anchor().isoformat()
        try:
            date.fromisoformat(target[:10])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"bad date: {target}") from exc
        try:
            res = attribute(d.warehouse, m, target, dim_list, baseline_days)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return res.as_dict()

    @router.post("/evals/run")
    def run_evals(limit: int | None = Query(default=None, ge=1, le=500)) -> dict[str, Any]:
        d = deps()
        ev = Evaluator(d.warehouse, d.registry, d.settings.evals_path, d.anchor())
        if limit:
            ev.cases = ev.cases[:limit]
        report = ev.compare()
        report["markdown"] = render_markdown(report)
        return report

    # -- knowledge base ---------------------------------------------------
    @router.get("/kb/stats")
    def kb_stats() -> dict[str, Any]:
        d = deps()
        from ..knowledge.store import KnowledgeStore

        stats = KnowledgeStore(d.warehouse).stats()
        retriever = d.kb_retriever()
        stats["retriever_backend"] = retriever.backend if retriever else None
        stats["method_default"] = d.settings.rag_method
        return stats

    @router.get("/kb/search")
    def kb_search(
        q: str = Query(min_length=1, max_length=300),
        k: int = Query(default=5, ge=1, le=20),
        method: str = Query(default="hybrid"),
    ) -> dict[str, Any]:
        d = deps()
        retriever = d.kb_retriever()
        if retriever is None:
            raise HTTPException(status_code=404, detail="knowledge base is empty; run `kb ingest`")
        try:
            result = retriever.search(q, k=k, method=method)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        payload = result.as_dict()
        payload["retriever_backend"] = retriever.backend
        return payload

    return router
