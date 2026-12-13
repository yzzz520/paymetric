"""Stage 3 · validation: a generated statement is guilty until proven read-only.

Everything here is AST-based via sqlglot; the raw-text keyword scan exists only as
a second net for constructs the parser might normalise away. The rules, and why
each one exists:

* **one statement** — a stacked ``; DROP TABLE`` survives naive string filters.
* **read-only** — only SELECT/UNION/WITH may reach the root. INSERT/UPDATE/DELETE
  (and therefore ``INSERT OR REPLACE``, a SQLite trap) are rejected outright.
* **table whitelist** — every table reference must be in ``QUERYABLE_TABLES``.
  Staging tables (``seed_*``, ``etl_run_log``) are excluded, so prompt injection
  cannot reach the dimension sources.
* **no cartesian product** — a join without ON/USING, or an explicit CROSS JOIN,
  is rejected: on this schema it is always a bug, never an intent.
* **forced LIMIT** — appended, not merely warned about, because an unbounded scan
  of the attempt fact table is how a dashboard query takes a cluster down.
* **column existence** — when a warehouse handle is supplied, referenced columns
  of whitelisted tables are checked against the physical schema.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from ..config import FORBIDDEN_KEYWORDS, QUERYABLE_TABLES, get_settings

_READ_ONLY_ROOTS = (exp.Select, exp.Union, exp.Subquery, exp.Query)


@dataclass
class ValidationResult:
    ok: bool
    sql: str
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    forced_limit: bool = False
    statement_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "tables": list(self.tables),
            "forced_limit": self.forced_limit,
            "statement_count": self.statement_count,
        }


_STR_LIT_RE = re.compile(r"'(?:[^']|'')*'")


def _strip_literals(sql: str) -> str:
    out = _STR_LIT_RE.sub("''", sql)
    out = re.sub(r"--[^\n]*", " ", out)
    out = re.sub(r"/\*.*?\*/", " ", out, flags=re.S)
    return out


class SQLValidator:
    def __init__(
        self,
        allowed_tables: Iterable[str] | None = None,
        max_rows: int | None = None,
        warehouse: Any | None = None,
        require_limit: bool = True,
    ) -> None:
        self.allowed = set(allowed_tables or QUERYABLE_TABLES)
        self.max_rows = max_rows or get_settings().max_rows
        self.warehouse = warehouse
        self.require_limit = require_limit
        self._col_cache: dict[str, set[str]] = {}

    # -- helpers ---------------------------------------------------------
    def _columns_of(self, table: str) -> set[str] | None:
        if self.warehouse is None:
            return None
        if table not in self._col_cache:
            try:
                self._col_cache[table] = set(self.warehouse.column_names(table))
            except Exception:  # noqa: BLE001
                return None
        return self._col_cache[table]

    def _cte_names(self, stmt: exp.Expression) -> set[str]:
        return {c.alias_or_name for c in stmt.find_all(exp.CTE) if c.alias_or_name}

    # -- main ------------------------------------------------------------
    def validate(self, sql: str) -> ValidationResult:
        raw = (sql or "").strip()
        reasons: list[str] = []
        warnings: list[str] = []
        if not raw:
            return ValidationResult(False, "", ["空 SQL"])

        # 1. keyword net on literal-stripped text
        stripped = _strip_literals(raw).lower()
        for kw in FORBIDDEN_KEYWORDS:
            if re.search(rf"\b{kw}\b", stripped):
                reasons.append(f"包含被禁止的关键字 {kw.upper()}（只允许只读查询）")
        if reasons:
            return ValidationResult(False, raw, reasons)

        # 2. parse
        try:
            parsed = [p for p in sqlglot.parse(raw, read="sqlite") if p is not None]
        except ParseError as exc:
            return ValidationResult(False, raw, [f"SQL 解析失败: {exc}"])

        if len(parsed) != 1:
            return ValidationResult(
                False, raw, [f"必须且只能包含 1 条语句，实际 {len(parsed)} 条"], statement_count=len(parsed)
            )
        stmt = parsed[0]

        # 3. read-only root
        if not isinstance(stmt, _READ_ONLY_ROOTS):
            return ValidationResult(
                False, raw, [f"只允许 SELECT 查询，实际根节点为 {type(stmt).__name__}"], statement_count=1
            )

        # 4. table whitelist
        ctes = self._cte_names(stmt)
        tables: list[str] = []
        for t in stmt.find_all(exp.Table):
            name = t.name
            if not name or name in ctes:
                continue
            if name not in tables:
                tables.append(name)
        for name in tables:
            if name not in self.allowed:
                reasons.append(f"表 {name} 不在白名单内（禁止跨域/内部表取数）")

        # 5. cartesian products
        for join in stmt.find_all(exp.Join):
            kind = str(join.side or "") + " " + str(join.kind or "")
            on = join.args.get("on")
            # sqlglot renders a conditionless JOIN as ``on=Boolean(True)``, so the
            # literal-TRUE case has to be treated as missing, not as a condition
            has_cond = join.args.get("using") is not None or (
                on is not None and not _is_true_literal(on)
            )
            if "CROSS" in kind.upper():
                reasons.append("禁止 CROSS JOIN（笛卡尔积）")
            elif not has_cond and not isinstance(join.this, exp.Subquery):
                reasons.append("JOIN 缺少 ON/USING 条件（笛卡尔积）")

        # 6. column existence (only for known tables)
        # Projections created by the query itself (``value``, ``rn``, ``cnt``) are
        # legal references in an outer SELECT, so aliases are collected first and
        # exempted; only qualified references to a physical table are checked.
        defined_aliases = {a.alias for a in stmt.find_all(exp.Alias) if a.alias}
        for col in stmt.find_all(exp.Column):
            name = col.name
            if not name or name == "*" or name in defined_aliases:
                continue
            qualifier = col.table
            if qualifier and qualifier in ctes:
                continue
            if qualifier:
                targets = [qualifier] if qualifier in tables else []
            else:
                targets = tables if (len(tables) == 1 and not ctes) else []
            for tname in targets:
                cols = self._columns_of(tname)
                if cols and name not in cols:
                    reasons.append(f"列 {tname}.{name} 不存在")

        if reasons:
            return ValidationResult(False, raw, reasons, warnings, tables, statement_count=1)

        # 7. LIMIT enforcement
        out_sql = raw.rstrip().rstrip(";")
        forced = False
        if self.require_limit:
            has_limit = stmt.args.get("limit") is not None or _has_toplevel_limit(stmt)
            if not has_limit:
                out_sql = f"{out_sql}\nLIMIT {self.max_rows}"
                forced = True
                warnings.append(f"未显式 LIMIT，已强制追加 LIMIT {self.max_rows}")

        return ValidationResult(
            True,
            out_sql,
            [],
            warnings,
            tables,
            forced_limit=forced,
            statement_count=1,
        )


def _is_true_literal(node: exp.Expression) -> bool:
    """A JOIN condition that is literally TRUE carries no join predicate."""
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Literal) and not node.is_string:
        return str(node.this).strip().upper() in ("TRUE", "1")
    return False


def _has_toplevel_limit(stmt: exp.Expression) -> bool:
    """True when the outermost query carries its own LIMIT."""
    cur = stmt
    while isinstance(cur, exp.Subquery):
        cur = cur.this
    if isinstance(cur, exp.Union):
        return cur.args.get("limit") is not None
    return cur.args.get("limit") is not None


def validate_sql(sql: str, warehouse: Any | None = None, max_rows: int | None = None) -> ValidationResult:
    return SQLValidator(warehouse=warehouse, max_rows=max_rows).validate(sql)
