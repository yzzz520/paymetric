"""sqlglot-based lineage extraction over the warehouse SQL.

Two levels, both derived from the AST rather than regex:

* **table level** — which tables a statement reads and which one it writes. The
  write target of ``INSERT INTO dws_x SELECT ... FROM dwd_y`` is ``dws_x``; the
  upstream is ``dwd_y``. Reads inside CTEs are resolved to their base tables.
* **column level** — for each output column of the target, which
  ``source_table.source_column`` pairs feed it. Derived from each SELECT item's
  expression tree: aliases are resolved through the statement's own FROM/JOIN
  aliases, so ``ch.cost_rate`` under ``LEFT JOIN dim_channel ch`` maps to
  ``dim_channel.cost_rate``, not ``ch.cost_rate``.

Known limits are reported, not hidden: a column with no table qualifier in a
multi-table statement cannot be attributed to one table, so it is emitted as
``unqualified`` and counted in ``stats.unqualified_columns``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

_LAYER_FILES = (
    "00_schema.sql",
    "10_ods.sql",
    "20_dwd.sql",
    "30_dim_scd2.sql",
    "40_dws.sql",
    "50_ads.sql",
)

#: statements that create something rather than read it
_DDL = (exp.Create, exp.Insert, exp.Update, exp.Delete, exp.Merge)


@dataclass
class ColumnSource:
    table: str | None
    column: str

    @property
    def ref(self) -> str:
        return f"{self.table}.{self.column}" if self.table else f"?.{self.column}"

    def as_dict(self) -> dict[str, Any]:
        return {"table": self.table, "column": self.column, "unqualified": self.table is None}


@dataclass
class StatementLineage:
    file: str
    index: int
    kind: str
    target: str | None
    target_kind: str          # table | view | unknown
    upstream: list[str] = field(default_factory=list)
    columns: dict[str, list[ColumnSource]] = field(default_factory=dict)
    sql: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "index": self.index,
            "kind": self.kind,
            "target": self.target,
            "target_kind": self.target_kind,
            "upstream": list(self.upstream),
            "columns": {k: [c.ref for c in v] for k, v in self.columns.items()},
        }


@dataclass
class ParseIssue:
    file: str
    index: int
    error: str
    snippet: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "index": self.index,
            "error": self.error,
            "snippet": self.snippet[:120],
        }


def split_sql(text: str) -> list[str]:
    from ..db.session import split_statements

    return split_statements(text)


def _alias_map(select: exp.Expression) -> dict[str, str]:
    """alias/name -> real table name for the tables visible in this SELECT."""
    m: dict[str, str] = {}
    for node in select.find_all(exp.Table):
        name = node.name
        if not name:
            continue
        m[node.alias_or_name] = name
        m.setdefault(name, name)
    return m


def _cte_map(stmt: exp.Expression) -> dict[str, exp.CTE]:
    out: dict[str, exp.CTE] = {}
    for cte in stmt.find_all(exp.CTE):
        alias = cte.alias_or_name
        if alias:
            out[alias] = cte
    return out


def _from_node(select: exp.Expression) -> exp.Expression | None:
    return select.args.get("from_") or select.args.get("from")


class ColumnResolver:
    """Resolve a column reference to the base table it ultimately comes from.

    Recurses through CTEs and subqueries: ``INSERT INTO ads ... SELECT country
    FROM dws`` where ``dws`` is fed by a CTE over ``dwd`` resolves to
    ``dwd_payment_attempt.country``. Ambiguity (two physical sources, or an
    expression the resolver cannot reduce to a single column) returns ``None``
    and the edge is reported as unqualified rather than guessed.
    """

    MAX_DEPTH = 6

    def __init__(self, ctes: dict[str, exp.CTE]) -> None:
        self.ctes = ctes

    def sources(self, select: exp.Expression) -> dict[str, tuple[str, object]]:
        out: dict[str, tuple[str, object]] = {}
        nodes: list[exp.Expression] = []
        frm = _from_node(select)
        if frm is not None and getattr(frm, "this", None) is not None:
            nodes.append(frm.this)
        for j in select.args.get("joins") or []:
            if getattr(j, "this", None) is not None:
                nodes.append(j.this)
        for n in nodes:
            if isinstance(n, exp.Table):
                name = n.name
                alias = n.alias_or_name or name
                if name in self.ctes:
                    out[alias] = ("cte", name)
                else:
                    out[alias] = ("table", name)
            elif isinstance(n, exp.Subquery):
                out[n.alias_or_name or ""] = ("subquery", n.this)
        return out

    def resolve(self, select: exp.Expression, col: exp.Column, depth: int = 0) -> tuple[str | None, str]:
        """Return (base_table, base_column) for one column reference."""
        if depth > self.MAX_DEPTH:
            return None, col.name
        srcs = self.sources(select)
        qualifier = col.table or None
        if qualifier and qualifier in srcs:
            kind, payload = srcs[qualifier]
            return self._follow(kind, payload, col.name, depth)
        if not qualifier:
            physical = [(k, p) for k, p in srcs.values() if k == "table"]
            if len(physical) == 1 and len(srcs) == 1:
                return physical[0][1], col.name  # type: ignore[return-value]
            if len(srcs) == 1:
                kind, payload = next(iter(srcs.values()))
                return self._follow(kind, payload, col.name, depth)
        return None, col.name

    def _follow(self, kind: str, payload: object, colname: str, depth: int) -> tuple[str | None, str]:
        if kind == "table":
            return str(payload), colname
        if kind == "cte":
            cte = self.ctes.get(str(payload))
            return self._resolve_in_select(cte.this, colname, depth) if cte is not None else (None, colname)
        if kind == "subquery" and isinstance(payload, exp.Expression):
            return self._resolve_in_select(payload, colname, depth)
        return None, colname

    def _resolve_in_select(
        self, select: exp.Expression | None, colname: str, depth: int
    ) -> tuple[str | None, str]:
        if select is None:
            return None, colname
        for item in getattr(select, "expressions", []):
            name = (
                item.alias
                if isinstance(item, exp.Alias)
                else (item.name if isinstance(item, exp.Column) else None)
            )
            if name != colname:
                continue
            inner = list(item.find_all(exp.Column))
            if len(inner) == 1:
                # a pass-through alias: keep following, and take the real name
                return self.resolve(select, inner[0], depth + 1)
            return None, colname
        return None, colname


def _column_sources(
    expr: exp.Expression,
    select: exp.Expression,
    resolver: ColumnResolver,
) -> list[ColumnSource]:
    out: list[ColumnSource] = []
    seen: set[str] = set()
    for col in expr.find_all(exp.Column):
        if not col.name or col.name == "*":
            continue
        table, base_col = resolver.resolve(select, col)
        ref = f"{table}.{base_col}" if table else f"?.{base_col}"
        if ref in seen:
            continue
        seen.add(ref)
        out.append(ColumnSource(table, base_col))
    return out


def _output_name(expr: exp.Expression, position: int) -> str:
    if isinstance(expr, exp.Alias):
        return expr.alias
    if isinstance(expr, exp.Column):
        return expr.name
    if isinstance(expr, exp.Star):
        return "*"
    return f"expr_{position}"


def _target_and_kind(stmt: exp.Expression) -> tuple[str | None, str]:
    if isinstance(stmt, exp.Create):
        kind = (stmt.args.get("kind") or "").upper()
        this = stmt.this
        if isinstance(this, exp.Schema):
            this = this.this
        name = this.name if isinstance(this, exp.Table) else None
        return name, ("view" if kind == "VIEW" else "table")
    if isinstance(stmt, (exp.Insert, exp.Update, exp.Delete, exp.Merge)):
        this = stmt.this
        if isinstance(this, exp.Schema):
            this = this.this
        name = this.name if isinstance(this, exp.Table) else None
        return name, "table"
    return None, "unknown"


def _insert_columns(stmt: exp.Insert) -> list[str]:
    this = stmt.this
    if isinstance(this, exp.Schema):
        return [c.name for c in this.expressions if isinstance(c, exp.Column | exp.Identifier)]
    return []


def lineage_of_statement(sql: str, file: str = "<sql>", index: int = 0) -> StatementLineage | None:
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
    except ParseError as exc:
        raise ParseError(str(exc)) from exc
    stmt = next((p for p in parsed if p is not None), None)
    if stmt is None:
        return None
    target, target_kind = _target_and_kind(stmt)
    kind = type(stmt).__name__.lower()
    if target is None and not isinstance(stmt, _DDL):
        return None

    select: exp.Expression | None = None
    if isinstance(stmt, exp.Create):
        candidate = stmt.args.get("expression")
        if isinstance(candidate, exp.Query):
            select = candidate
        elif isinstance(candidate, exp.Schema):
            inner = candidate.args.get("expression")
            if isinstance(inner, exp.Query):
                select = inner
    elif isinstance(stmt, exp.Insert):
        candidate = stmt.args.get("expression")
        if isinstance(candidate, exp.Query):
            select = candidate
    elif isinstance(stmt, (exp.Update, exp.Delete, exp.Merge)):
        select = stmt
    elif isinstance(stmt, exp.Query):
        select = stmt

    upstream: list[str] = []
    ctes = _cte_map(stmt)
    if select is not None:
        # whole-statement alias map: covers CTE bodies and subqueries, which is
        # what INSERT ... WITH ... SELECT needs
        aliases_all = _alias_map(stmt)
        for name in aliases_all.values():
            if name in ctes or name == target or name in upstream:
                continue
            upstream.append(name)

    columns: dict[str, list[ColumnSource]] = {}
    if isinstance(stmt, exp.Create) and target_kind == "table" and select is None:
        # CREATE TABLE: declared columns exist but have no upstream expression
        this = stmt.this
        schema = this if isinstance(this, exp.Schema) else None
        if schema is not None:
            for col in schema.expressions:
                if isinstance(col, exp.ColumnDef):
                    columns[col.name] = []
    elif select is not None:
        resolver = ColumnResolver(ctes)
        if isinstance(stmt, exp.Insert):
            explicit = _insert_columns(stmt)
            source_select = select if isinstance(select, exp.Query) else None
            items = list(source_select.expressions) if source_select is not None else []
            scope = source_select if source_select is not None else select
            for i, item in enumerate(items):
                name = explicit[i] if i < len(explicit) else _output_name(item, i)
                if name == "*":
                    continue
                columns[name] = _column_sources(item, scope, resolver)
        elif isinstance(stmt, exp.Create) and target_kind == "view" and isinstance(select, exp.Query):
            for i, item in enumerate(select.expressions):
                name = _output_name(item, i)
                if name == "*":
                    continue
                columns[name] = _column_sources(item, select, resolver)
        elif isinstance(stmt, exp.Create):
            this = stmt.this
            schema = this if isinstance(this, exp.Schema) else None
            if schema is not None:
                for col in schema.expressions:
                    if isinstance(col, exp.ColumnDef):
                        columns[col.name] = []
        elif isinstance(stmt, (exp.Update, exp.Delete)):
            for assign in stmt.find_all(exp.EQ):
                left = assign.this
                if isinstance(left, exp.Column):
                    columns[left.name] = _column_sources(assign.expression, select, resolver)

    return StatementLineage(
        file=file,
        index=index,
        kind=kind,
        target=target,
        target_kind=target_kind,
        upstream=upstream,
        columns=columns,
        sql=sql.strip(),
    )


@dataclass
class FileLineage:
    file: str
    statements: list[StatementLineage] = field(default_factory=list)
    issues: list[ParseIssue] = field(default_factory=list)


def parse_sql_file(path: str | Path) -> FileLineage:
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    out = FileLineage(file=p.name)
    for i, stmt_sql in enumerate(split_sql(text)):
        try:
            lin = lineage_of_statement(stmt_sql, file=p.name, index=i)
        except ParseError as exc:
            out.issues.append(ParseIssue(p.name, i, str(exc), stmt_sql))
            continue
        if lin is not None:
            out.statements.append(lin)
    return out


def parse_warehouse(warehouse_dir: str | Path) -> list[FileLineage]:
    d = Path(warehouse_dir)
    files = [d / n for n in _LAYER_FILES if (d / n).exists()]
    extra = sorted(set(d.glob("*.sql")) - set(files))
    return [parse_sql_file(f) for f in [*files, *extra]]


_COL_RE = re.compile(r"\b([a-z_][a-z0-9_]*)\b")


def columns_in_expression(expr_sql: str) -> list[str]:
    """Column names referenced by a metric's numerator/denominator expression."""
    try:
        node = sqlglot.parse_one(f"SELECT {expr_sql}", read="sqlite")
    except ParseError:
        return []
    names: list[str] = []
    for col in node.find_all(exp.Column):
        if col.name and col.name not in names:
            names.append(col.name)
    return names


def table_refs_in_expression(expr_sql: str) -> list[str]:
    try:
        node = sqlglot.parse_one(f"SELECT {expr_sql}", read="sqlite")
    except ParseError:
        return []
    return [t.name for t in node.find_all(exp.Table) if t.name]


def iter_statements(lineages: Iterable[FileLineage]) -> Iterable[StatementLineage]:
    for fl in lineages:
        for st in fl.statements:
            yield st
