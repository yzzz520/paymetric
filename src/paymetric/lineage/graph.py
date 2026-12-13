"""Lineage graph: nodes = tables/views/metrics, edges = data flow.

Direction convention: every edge points **upstream -> downstream** (data flow).
``get_lineage(node)`` returns the node's own schema plus both directions, which
is what an on-call engineer needs: "what broke this table" and "what does this
table break".

Metrics are first-class nodes. A metric's upstream is the semantic view it
compiles against, plus the physical columns its numerator/denominator touch — so
"if I rename v_sem_payment.cost_usd, which metrics break" is a graph query, not
a grep.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from ..semantic.model import MetricDef
from .parser import (
    FileLineage,
    StatementLineage,
    columns_in_expression,
    parse_warehouse,
)


@dataclass
class TableNode:
    name: str
    kind: str = "table"          # table | view | metric
    layer: str = "unknown"
    file: str | None = None
    columns: dict[str, list[str]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.name,
            "kind": self.kind,
            "layer": self.layer,
            "file": self.file,
            "column_count": len(self.columns),
        }


@dataclass
class TableEdge:
    src: str
    dst: str

    def as_dict(self) -> dict[str, str]:
        return {"from": self.src, "to": self.dst}


@dataclass
class ColumnEdge:
    src_table: str | None
    src_column: str
    dst_table: str
    dst_column: str

    @property
    def src_ref(self) -> str:
        return f"{self.src_table}.{self.src_column}" if self.src_table else f"?.{self.src_column}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "from": self.src_ref,
            "to": f"{self.dst_table}.{self.dst_column}",
            "unqualified": self.src_table is None,
        }


def _layer_of(filename: str) -> str:
    if filename.startswith("00"):
        return "00_schema"
    if filename.startswith("10"):
        return "10_ods"
    if filename.startswith("20"):
        return "20_dwd"
    if filename.startswith("30"):
        return "30_dim"
    if filename.startswith("40"):
        return "40_dws"
    if filename.startswith("50"):
        return "50_ads"
    return "other"


@dataclass
class LineageGraph:
    nodes: dict[str, TableNode] = field(default_factory=dict)
    edges: list[TableEdge] = field(default_factory=list)
    column_edges: list[ColumnEdge] = field(default_factory=list)
    metrics: dict[str, MetricDef] = field(default_factory=dict)
    parse_issues: list[dict[str, Any]] = field(default_factory=list)
    statements: list[StatementLineage] = field(default_factory=list)

    # ---- construction --------------------------------------------------
    @classmethod
    def from_files(cls, files: Iterable[FileLineage], metrics: Iterable[MetricDef] = ()) -> "LineageGraph":
        g = cls()
        seen_edges: set[tuple[str, str]] = set()
        seen_col_edges: set[tuple[str, str, str, str]] = set()

        for fl in files:
            for issue in fl.issues:
                g.parse_issues.append(issue.as_dict())
            for st in fl.statements:
                g.statements.append(st)
                if st.target is None:
                    continue
                node = g.nodes.get(st.target)
                if node is None:
                    node = TableNode(
                        name=st.target,
                        kind=st.target_kind,
                        layer=_layer_of(st.file),
                        file=st.file,
                    )
                    g.nodes[st.target] = node
                else:
                    node.kind = st.target_kind or node.kind
                    node.layer = node.layer if node.layer != "unknown" else _layer_of(st.file)
                    node.file = node.file or st.file
                for col, srcs in st.columns.items():
                    node.columns[col] = [s.ref for s in srcs]
                    for s in srcs:
                        key = (s.table or "", s.column, st.target, col)
                        if key in seen_col_edges:
                            continue
                        seen_col_edges.add(key)
                        g.column_edges.append(ColumnEdge(s.table, s.column, st.target, col))
                for up in st.upstream:
                    if up == st.target:
                        continue
                    if up not in g.nodes:
                        g.nodes[up] = TableNode(name=up, kind="table", layer="external")
                    key = (up, st.target)
                    if key not in seen_edges:
                        seen_edges.add(key)
                        g.edges.append(TableEdge(up, st.target))

        for m in metrics:
            g.add_metric(m)
        return g

    @classmethod
    def build(
        cls,
        warehouse_dir: str | None = None,
        metrics: Iterable[MetricDef] = (),
    ) -> "LineageGraph":
        from ..config import get_settings

        d = warehouse_dir or get_settings().warehouse_dir
        return cls.from_files(parse_warehouse(d), metrics)

    def add_metric(self, m: MetricDef) -> None:
        self.metrics[m.metric] = m
        name = f"metric:{m.metric}"
        node = TableNode(name=name, kind="metric", layer=m.domain, file="metrics/", columns={})
        expr_cols: list[str] = []
        for expr in (m.numerator, m.denominator):
            if expr:
                for c in columns_in_expression(expr):
                    if c not in expr_cols:
                        expr_cols.append(c)
        node.columns = {c: [f"{m.source}.{c}"] for c in expr_cols}
        self.nodes[name] = node
        if m.source not in self.nodes:
            self.nodes[m.source] = TableNode(name=m.source, kind="view", layer="semantic")
        self.edges.append(TableEdge(m.source, name))
        for c in expr_cols:
            self.column_edges.append(ColumnEdge(m.source, c, name, c))

    # ---- queries -------------------------------------------------------
    def node(self, name: str) -> TableNode:
        key = name if name in self.nodes else f"metric:{name}"
        if key not in self.nodes:
            raise KeyError(f"unknown lineage node: {name}")
        return self.nodes[key]

    def _adjacent(self, name: str, direction: str) -> list[str]:
        if direction == "upstream":
            return [e.src for e in self.edges if e.dst == name]
        return [e.dst for e in self.edges if e.src == name]

    def upstream_of(self, name: str, depth: int | None = None) -> list[str]:
        return self._closure(name, "upstream", depth)

    def downstream_of(self, name: str, depth: int | None = None) -> list[str]:
        return self._closure(name, "downstream", depth)

    def _closure(self, name: str, direction: str, depth: int | None) -> list[str]:
        out: list[str] = []
        frontier = [name]
        level = 0
        while frontier and (depth is None or level < depth):
            nxt: list[str] = []
            for cur in frontier:
                for adj in self._adjacent(cur, direction):
                    if adj not in out and adj != name:
                        out.append(adj)
                        nxt.append(adj)
            frontier = nxt
            level += 1
        return out

    def columns_of(self, name: str) -> dict[str, list[str]]:
        return dict(self.node(name).columns)

    def column_lineage(self, table: str, column: str | None = None) -> list[ColumnEdge]:
        return [
            e
            for e in self.column_edges
            if e.dst_table == table and (column is None or e.dst_column == column)
        ]

    def resolve(self, name: str, depth: int | None = None) -> dict[str, Any]:
        node = self.node(name)
        cols = {
            col: srcs
            for col, srcs in node.columns.items()
            if srcs or node.kind in ("table", "view")
        }
        return {
            "table": node.name,
            "kind": node.kind,
            "layer": node.layer,
            "file": node.file,
            "upstream": self.upstream_of(node.name, depth),
            "downstream": self.downstream_of(node.name, depth),
            "columns": cols,
            "column_edges": [e.as_dict() for e in self.column_lineage(node.name)],
        }

    def affected_metrics(self, table_or_view: str) -> list[str]:
        """Metrics whose source is (transitively) built from this table."""
        affected: list[str] = []
        for name, node in self.nodes.items():
            if node.kind != "metric":
                continue
            ups = set(self.upstream_of(name))
            if table_or_view in ups:
                affected.append(name.replace("metric:", "", 1))
        return sorted(affected)

    # ---- reporting -----------------------------------------------------
    def stats(self) -> dict[str, Any]:
        unqualified = sum(1 for e in self.column_edges if e.src_table is None)
        return {
            "tables": len([n for n in self.nodes.values() if n.kind != "metric"]),
            "views": len([n for n in self.nodes.values() if n.kind == "view"]),
            "metrics": len(self.metrics),
            "table_edges": len(self.edges),
            "column_edges": len(self.column_edges),
            "unqualified_columns": unqualified,
            "statements": len(self.statements),
            "parse_issues": len(self.parse_issues),
            "layers": sorted({n.layer for n in self.nodes.values()}),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "stats": self.stats(),
            "nodes": [n.as_dict() for n in self.nodes.values()],
            "edges": [e.as_dict() for e in self.edges],
            "column_edges": [e.as_dict() for e in self.column_edges],
            "metrics": sorted(self.metrics),
            "parse_issues": self.parse_issues,
        }


def build_graph(warehouse_dir: str | None = None, metrics: Iterable[MetricDef] = ()) -> LineageGraph:
    return LineageGraph.build(warehouse_dir=warehouse_dir, metrics=metrics)
