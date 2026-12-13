"""DSL -> SQL compilation.

One metric definition, one compiler, one output shape. Every metric — ratio,
scalar or percentile — compiles to a *value CTE* that yields
``(dims..., value)``; period-over-period simply joins two such CTEs. That single
invariant is what keeps the semantic layer auditable: whatever the metric, the
caller gets the same column contract back, and comparison is a join, not a
second dialect of SQL.

Deliberate choices worth defending in review:

* ``NULLIF(denominator, 0)`` — a zero-traffic slice returns NULL, not 0. A rate
  of 0% and "no traffic" are different facts and the dashboard must not merge
  them (this is the single most common source of wrong success-rate alerts).
* SCD2 correctness is pushed down to ``v_sem_payment`` (as-of join), so no metric
  YAML can accidentally price historical volume with today's take rate.
* ``grain`` is enforced here: requesting a dimension the metric does not declare
  raises instead of silently producing a meaningless group.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from ..config import QUERYABLE_TABLES, get_settings
from ..db.session import quote_ident
from .model import MetricDef, TIME_GRAINS

Dialect = Literal["sqlite", "postgres", "doris"]

_OPEN_START = "1970-01-01"
_OPEN_END = "9999-12-31"


@dataclass(frozen=True)
class TimeWindow:
    start: str
    end: str

    @classmethod
    def full(cls) -> "TimeWindow":
        return cls(_OPEN_START, _OPEN_END)

    @classmethod
    def of(cls, start: str | date, end: str | date) -> "TimeWindow":
        return cls(_as_iso(start), _as_iso(end))

    @property
    def n_days(self) -> int:
        d0 = date.fromisoformat(self.start)
        d1 = date.fromisoformat(self.end)
        return max(1, (d1 - d0).days + 1)

    def previous(self) -> "TimeWindow":
        """The window of equal length immediately before this one."""
        d0 = date.fromisoformat(self.start)
        d1 = date.fromisoformat(self.end)
        span = (d1 - d0).days + 1
        prev_end = d0 - timedelta(days=1)
        prev_start = prev_end - timedelta(days=span - 1)
        return TimeWindow(prev_start.isoformat(), prev_end.isoformat())

    def as_dict(self) -> dict[str, str]:
        return {"start": self.start, "end": self.end}


def _as_iso(v: str | date) -> str:
    if isinstance(v, date):
        return v.isoformat()
    return str(v)[:10]


def bucket_expr(column: str, grain: str, dialect: Dialect = "sqlite") -> str:
    if grain not in TIME_GRAINS:
        raise ValueError(f"unsupported grain: {grain}")
    if grain == "day":
        return column
    if dialect == "sqlite":
        if grain == "week":
            return f"strftime('%Y-%W', {column})"
        return f"strftime('%Y-%m', {column})"
    # PostgreSQL / Doris share date_trunc + to_char semantics closely enough
    if grain == "week":
        return f"to_char(date_trunc('week', CAST({column} AS DATE)), 'IYYY-IW')"
    return f"to_char(CAST({column} AS DATE), 'YYYY-MM')"


@dataclass
class CompiledQuery:
    """A compiled metric query plus everything needed to explain it."""

    metric: str
    sql: str
    params: dict[str, Any]
    dims: list[str]
    granularity: str | None
    window: TimeWindow
    compare: bool = False
    prev_window: TimeWindow | None = None
    columns: list[str] = field(default_factory=list)

    @property
    def sql_chars(self) -> int:
        return len(self.sql)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "dims": list(self.dims),
            "granularity": self.granularity,
            "window": self.window.as_dict(),
            "prev_window": self.prev_window.as_dict() if self.prev_window else None,
            "compare": self.compare,
            "columns": list(self.columns),
            "sql_chars": self.sql_chars,
            "sql": self.sql,
            "params": dict(self.params),
        }


@dataclass
class MetricComponents:
    """Numerator/denominator at a grain — the input to attribution."""

    metric: str
    sql: str
    dims: list[str]
    window: TimeWindow

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "dims": list(self.dims),
            "window": self.window.as_dict(),
            "sql": self.sql,
        }


class MetricCompiler:
    def __init__(self, dialect: Dialect = "sqlite", max_rows: int | None = None) -> None:
        self.dialect = dialect
        self.max_rows = max_rows if max_rows is not None else get_settings().max_rows

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _check_source(m: MetricDef) -> str:
        if m.source not in QUERYABLE_TABLES:
            raise ValueError(f"metric {m.metric}: source {m.source!r} is not queryable")
        return m.source

    def _dims_and_group(
        self,
        dims: list[str],
        granularity: str | None,
        m: MetricDef,
        *,
        alias_time: str = "date_bucket",
    ) -> tuple[list[str], list[str]]:
        select_parts: list[str] = []
        group_parts: list[str] = []
        if granularity:
            expr = bucket_expr(m.time_column, granularity, self.dialect)
            select_parts.append(f"{expr} AS {quote_ident(alias_time)}")
            group_parts.append(expr)
        for d in dims:
            select_parts.append(f"{quote_ident(d)} AS {quote_ident(d)}")
            group_parts.append(quote_ident(d))
        return select_parts, group_parts

    def _where(self, m: MetricDef, start_p: str, end_p: str, extra: list[str] | None) -> str:
        clauses = [f"{m.time_column} BETWEEN :{start_p} AND :{end_p}"]
        if m.filters.exclude:
            clauses.append(" AND ".join(f"NOT ({e})" for e in m.filters.exclude))
        for e in extra or []:
            clauses.append(f"({e})")
        return " AND ".join(clauses)

    def _value_expr(self, m: MetricDef) -> str:
        if m.kind == "ratio":
            return f"CAST(({m.numerator}) AS REAL) / NULLIF(({m.denominator}), 0)"
        if m.kind == "scalar":
            return f"({m.numerator})"
        raise ValueError(f"{m.metric}: percentile metrics use _percentile_cte")

    def _ratio_cte(
        self,
        m: MetricDef,
        dims: list[str],
        granularity: str | None,
        start_p: str,
        end_p: str,
        extra: list[str] | None,
    ) -> str:
        select_parts, group_parts = self._dims_and_group(dims, granularity, m)
        value = self._value_expr(m)
        cols = ", ".join([*select_parts, f"{value} AS value"])
        sql = f"SELECT {cols} FROM {self._check_source(m)} WHERE {self._where(m, start_p, end_p, extra)}"
        if group_parts:
            sql += f" GROUP BY {', '.join(group_parts)}"
        return sql

    def _percentile_cte(
        self,
        m: MetricDef,
        dims: list[str],
        granularity: str | None,
        start_p: str,
        end_p: str,
        extra: list[str] | None,
    ) -> str:
        spec = m.percentile
        if spec is None:  # pragma: no cover - guarded by model validation
            raise ValueError(f"{m.metric}: missing percentile spec")
        select_parts, group_parts = self._dims_and_group(dims, granularity, m)
        partition = ", ".join(group_parts) if group_parts else "1"
        col = spec.column
        rank = spec.rank_pct
        inner = (
            f"SELECT {', '.join([*select_parts, col])}, "
            f"ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY {col}) AS rn, "
            f"COUNT(*) OVER (PARTITION BY {partition}) AS cnt "
            f"FROM {self._check_source(m)} WHERE {self._where(m, start_p, end_p, extra)}"
        )
        # The derived table exposes the *aliases*, so the outer projection and
        # GROUP BY must reference output names (date_bucket / dims), not the
        # source expressions.
        outer_sel: list[str] = []
        outer_group: list[str] = []
        if granularity:
            outer_sel.append(f"{quote_ident('date_bucket')} AS {quote_ident('date_bucket')}")
            outer_group.append(quote_ident("date_bucket"))
        for d in dims:
            outer_sel.append(f"{quote_ident(d)} AS {quote_ident(d)}")
            outer_group.append(quote_ident(d))
        outer_sel.append(f"MIN(CASE WHEN rn * 100 >= {rank} * cnt THEN {col} END) AS value")
        sql = f"SELECT {', '.join(outer_sel)} FROM ({inner}) _ranked"
        if outer_group:
            sql += f" GROUP BY {', '.join(outer_group)}"
        return sql

    def _cte(
        self,
        m: MetricDef,
        dims: list[str],
        granularity: str | None,
        start_p: str,
        end_p: str,
        extra: list[str] | None,
    ) -> str:
        if m.kind == "percentile":
            return self._percentile_cte(m, dims, granularity, start_p, end_p, extra)
        return self._ratio_cte(m, dims, granularity, start_p, end_p, extra)

    def _key_cols(self, dims: list[str], granularity: str | None) -> list[str]:
        return ([("date_bucket")] if granularity else []) + list(dims)

    # -- public API ------------------------------------------------------
    def compile(
        self,
        m: MetricDef,
        dims: list[str] | None = None,
        window: TimeWindow | None = None,
        granularity: str | None = None,
        compare: bool = False,
        extra_filters: list[str] | None = None,
        limit: int | None = None,
    ) -> CompiledQuery:
        dims = list(dims or [])
        ok, illegal = m.supports(dims)
        if not ok:
            raise ValueError(f"metric {m.metric} does not support dimensions {illegal}")
        if granularity and granularity not in TIME_GRAINS:
            raise ValueError(f"unsupported granularity: {granularity}")
        if granularity and "date_bucket" in dims:
            raise ValueError("'date_bucket' is implied by granularity; do not pass it as a dim")

        window = window or TimeWindow.full()
        prev = window.previous() if compare else None
        params: dict[str, Any] = {"p_start": window.start, "p_end": window.end}
        lim = int(limit or self.max_rows)

        cur_cte = self._cte(m, dims, granularity, "p_start", "p_end", extra_filters)
        keys = self._key_cols(dims, granularity)
        order = (
            f"{quote_ident('date_bucket')} ASC"
            if granularity
            else ("value DESC" if keys else "value DESC")
        )

        if not compare:
            sql = f"WITH base AS (\n{cur_cte}\n)\nSELECT * FROM base"
            if keys:
                sql += f" ORDER BY {order}"
            sql += f" LIMIT {lim}"
            columns = [*keys, "value"]
        else:
            assert prev is not None
            params.update({"p_prev_start": prev.start, "p_prev_end": prev.end})
            prev_cte = self._cte(m, dims, granularity, "p_prev_start", "p_prev_end", extra_filters)
            on_clause = (
                " AND ".join(f'cur.{quote_ident(k)} = prev.{quote_ident(k)}' for k in keys)
                if keys
                else "1 = 1"
            )
            sel = [f'cur.{quote_ident(k)} AS {quote_ident(k)}' for k in keys]
            sel += [
                "cur.value AS value",
                "prev.value AS prev_value",
                "cur.value - prev.value AS delta",
                "CASE WHEN prev.value IS NULL OR prev.value = 0 THEN NULL "
                "ELSE (cur.value - prev.value) / prev.value END AS delta_pct",
            ]
            sql = (
                f"WITH cur AS (\n{cur_cte}\n),\nprev AS (\n{prev_cte}\n)\n"
                f"SELECT {', '.join(sel)}\nFROM cur LEFT JOIN prev ON {on_clause}"
            )
            if keys:
                sql += f" ORDER BY {quote_ident(keys[0])} ASC"
            sql += f" LIMIT {lim}"
            columns = [*keys, "value", "prev_value", "delta", "delta_pct"]

        return CompiledQuery(
            metric=m.metric,
            sql=sql,
            params=params,
            dims=dims,
            granularity=granularity,
            window=window,
            compare=compare,
            prev_window=prev,
            columns=columns,
        )

    def compile_components(
        self,
        m: MetricDef,
        dims: list[str],
        window: TimeWindow,
        granularity: str | None = None,
        extra_filters: list[str] | None = None,
    ) -> MetricComponents:
        """Numerator and denominator side by side — attribution needs both."""
        if m.kind != "ratio" or not m.denominator:
            raise ValueError(f"{m.metric}: component decomposition needs a ratio metric")
        ok, illegal = m.supports(dims)
        if not ok:
            raise ValueError(f"metric {m.metric} does not support dimensions {illegal}")
        select_parts, group_parts = self._dims_and_group(dims, granularity, m)
        cols = ", ".join(
            [
                *select_parts,
                f"CAST(({m.numerator}) AS REAL) AS num",
                f"CAST(({m.denominator}) AS REAL) AS den",
            ]
        )
        sql = (
            f"SELECT {cols} FROM {self._check_source(m)} "
            f"WHERE {self._where(m, 'p_start', 'p_end', extra_filters)}"
        )
        if group_parts:
            sql += f" GROUP BY {', '.join(group_parts)}"
        return MetricComponents(
            metric=m.metric,
            sql=sql,
            dims=list(dims),
            window=window,
        )

    def compile_all_dims(self, m: MetricDef, window: TimeWindow, compare: bool = False) -> CompiledQuery:
        """Total value with no dimension breakdown."""
        return self.compile(m, dims=[], window=window, compare=compare)
