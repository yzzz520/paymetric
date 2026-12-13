"""Engine/session plumbing plus the warehouse build + query surface.

``Warehouse`` is the single object every other module talks to: the SQL runner,
the semantic layer compiler, the NL executor, the API and the MCP server all
share it. SQLite is the default backend (zero external services, so the whole
test suite is offline); the same SQL runs on PostgreSQL via ``PAYMETRIC_DB_URL``.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.pool import StaticPool

from ..config import Settings, get_settings

_LAYER_ORDER = (
    "00_schema.sql",
    "10_ods.sql",
    "20_dwd.sql",
    "30_dim_scd2.sql",
    "40_dws.sql",
    "50_ads.sql",
    "60_kb.sql",
)


def build_engine(db_url: str | None = None, settings: Settings | None = None) -> Engine:
    """Create an Engine. ``sqlite://`` (memory) gets a shared StaticPool so every
    session sees the same database handle."""
    st = settings or get_settings()
    url = db_url or f"sqlite:///{st.sqlite_path}"
    kwargs: dict[str, Any] = {"future": True}
    if url in ("sqlite://", "sqlite:///:memory:"):
        kwargs.update(
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    else:
        kwargs.update(connect_args={"check_same_thread": False, "timeout": 30})
    engine = create_engine(url, **kwargs)

    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            # the mart build sorts 10^4-10^5 rows; keeping temp b-trees in memory
            # avoids a temp-file round trip and makes the local run deterministic
            cur.execute("PRAGMA temp_store=MEMORY")
            cur.execute("PRAGMA cache_size=-65536")
            cur.close()

    return engine


@dataclass
class QueryResult:
    sql: str
    columns: list[str]
    rows: list[tuple[Any, ...]]
    elapsed_ms: float
    truncated: bool = False

    def as_dicts(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, r)) for r in self.rows]

    @property
    def row_count(self) -> int:
        return len(self.rows)


@dataclass
class BuildReport:
    statements: int = 0
    elapsed_ms: float = 0.0
    layer_rows: dict[str, int] = field(default_factory=dict)
    stage_ms: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "statements": self.statements,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "layer_rows": dict(self.layer_rows),
            "stage_ms": {k: round(v, 2) for k, v in self.stage_ms.items()},
        }


#: Full-table row counts reported by the build. Ordered ODS -> ADS.
COUNTED_TABLES: tuple[str, ...] = (
    "ods_payment_event",
    "dwd_payment_attempt",
    "dwd_refund",
    "dwd_chargeback",
    "dwd_recon_diff",
    "dim_merchant",
    "dim_channel",
    "dim_country",
    "dim_fx_rate",
    "dim_date",
    "dws_pay_succ_1h",
    "dws_merchant_day",
    "ads_pay_success_rate",
    "ads_channel_cost",
    "ads_recon_diff",
    "v_sem_payment",
)


def split_statements(sql_text: str) -> list[str]:
    """Split a .sql file on top-level semicolons.

    Handles ``--`` line comments and single-quoted literals so DDL comments that
    contain a semicolon never break the split. Only used for the report/metric
    bookkeeping — execution goes through ``executescript`` which is exact.
    """
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql_text)
    in_str = False
    while i < n:
        ch = sql_text[i]
        if in_str:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and sql_text[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_str = False
            i += 1
            continue
        if ch == "'":
            in_str = True
            buf.append(ch)
            i += 1
            continue
        if ch == "-" and sql_text.startswith("--", i):
            j = sql_text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


class Warehouse:
    """Owned warehouse handle: build, query, introspect."""

    def __init__(self, engine: Engine | None = None, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.engine = engine or build_engine(settings=self.settings)
        self._statements = 0

    # -- lifecycle ------------------------------------------------------
    @classmethod
    def in_memory(cls, settings: Settings | None = None) -> "Warehouse":
        return cls(build_engine("sqlite://", settings=settings), settings=settings)

    @classmethod
    def from_file(cls, path: str | Path, settings: Settings | None = None) -> "Warehouse":
        return cls(build_engine(f"sqlite:///{Path(path)}", settings=settings), settings=settings)

    def close(self) -> None:
        self.engine.dispose()

    # -- build ----------------------------------------------------------
    def reset(self) -> None:
        with self.engine.begin() as conn:
            rows = conn.exec_driver_sql(
                "SELECT type, name FROM sqlite_master WHERE type IN ('table','view') "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        with self.engine.begin() as conn:
            for kind, name in rows:
                conn.exec_driver_sql(f'DROP {kind.upper()} IF EXISTS "{name}"')

    def build(self, reset: bool = True, sql_dir: Path | None = None) -> BuildReport:
        """Execute every warehouse layer in order. Returns real measured row counts."""
        d = sql_dir or self.settings.warehouse_dir
        if reset:
            self.reset()
        report = BuildReport()
        t_all = time.perf_counter()
        for name in _LAYER_ORDER:
            path = d / name
            if not path.exists():
                raise FileNotFoundError(f"warehouse layer missing: {path}")
            text = path.read_text(encoding="utf-8")
            stmts = split_statements(text)
            t0 = time.perf_counter()
            self._exec_script(text)
            report.stage_ms[name] = (time.perf_counter() - t0) * 1000
            report.statements += max(1, len(stmts))
        report.elapsed_ms = (time.perf_counter() - t_all) * 1000
        report.layer_rows = self.table_counts()
        return report

    def _exec_script(self, text: str) -> None:
        raw = self.engine.raw_connection()
        try:
            raw.driver_connection.executescript(text)
            raw.commit()
        finally:
            raw.close()

    def exec_sql(self, text: str) -> None:
        """Run a maintenance script (e.g. an UPDATE used to build SCD2 history)."""
        self._exec_script(text)

    # -- introspection --------------------------------------------------
    def table_counts(self, tables: Iterable[str] | None = None) -> dict[str, int]:
        names = list(tables or COUNTED_TABLES)
        out: dict[str, int] = {}
        with self.engine.connect() as conn:
            for name in names:
                try:
                    row = conn.exec_driver_sql(f'SELECT COUNT(*) FROM "{name}"').fetchone()
                except Exception:  # noqa: BLE001 - a missing view is reported as absent
                    out[name] = -1
                    continue
                out[name] = int(row[0]) if row else 0
        return out

    def column_names(self, table: str) -> list[str]:
        with self.engine.connect() as conn:
            cur = conn.exec_driver_sql(f'PRAGMA table_info("{table}")')
            return [r[1] for r in cur.fetchall()]

    # -- query ----------------------------------------------------------
    def query(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        max_rows: int | None = None,
        read_only: bool = False,
    ) -> QueryResult:
        """Execute a statement and return at most ``max_rows`` rows.

        ``read_only`` sets ``PRAGMA query_only`` for the duration of the call and
        resets it before the connection returns to the pool. It is the safety net
        for untrusted SQL (the ablation's schema-only arm executes model output
        without a validator): a write attempt fails at the database instead of
        destroying the warehouse. It is *not* a substitute for the SQL validator.
        """
        limit = max_rows if max_rows is not None else self.settings.max_rows
        t0 = time.perf_counter()
        with self.engine.connect() as conn:
            if read_only and self.engine.dialect.name == "sqlite":
                conn.exec_driver_sql("PRAGMA query_only=ON")
            try:
                if isinstance(params, dict):
                    cur = conn.exec_driver_sql(sql, params)
                else:
                    cur = conn.exec_driver_sql(sql, tuple(params or ()))
                columns = list(cur.keys()) if cur.returns_rows else []
                rows = cur.fetchmany(limit + 1) if cur.returns_rows else []
            finally:
                if read_only and self.engine.dialect.name == "sqlite":
                    try:
                        conn.exec_driver_sql("PRAGMA query_only=OFF")
                    except Exception:  # noqa: BLE001 - connection already broken
                        pass
        elapsed = (time.perf_counter() - t0) * 1000
        truncated = len(rows) > limit
        return QueryResult(
            sql=sql,
            columns=columns,
            rows=[tuple(r) for r in rows[:limit]],
            elapsed_ms=elapsed,
            truncated=truncated,
        )

    def query_dicts(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return self.query(sql, params).as_dicts()

    def scalar(self, sql: str, params: Any = None) -> Any:
        res = self.query(sql, params, max_rows=1)
        return res.rows[0][0] if res.rows else None

    # -- bulk load ------------------------------------------------------
    def load(
        self,
        table: str,
        rows: Iterable[dict[str, Any]],
        batch: int = 1000,
    ) -> int:
        rows = list(rows)
        if not rows:
            return 0
        from .models import ALL_TABLES

        tbl = ALL_TABLES[table]
        cols = [c.name for c in tbl.columns]
        keys = [c for c in cols if any(c in r for r in rows[:50])]
        payload = [{k: r.get(k) for k in keys} for r in rows]
        total = 0
        with self.engine.begin() as conn:
            for i in range(0, len(payload), batch):
                conn.execute(tbl.insert(), payload[i : i + batch])
                total += len(payload[i : i + batch])
        return total

    # -- helpers --------------------------------------------------------
    def explain(self, sql: str) -> str:
        with self.engine.connect() as conn:
            rows = conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}").fetchall()
        return "\n".join(" | ".join(str(c) for c in r) for r in rows)

    def objects(self) -> dict[str, list[str]]:
        with self.engine.connect() as conn:
            rows = conn.exec_driver_sql(
                "SELECT type, name FROM sqlite_master WHERE type IN ('table','view') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
        out: dict[str, list[str]] = {"table": [], "view": []}
        for kind, name in rows:
            out.setdefault(kind, []).append(name)
        return out


_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def quote_ident(name: str) -> str:
    """Quote an identifier after validating it — used by the metric compiler."""
    if not _IDENT.match(name):
        raise ValueError(f"illegal identifier: {name!r}")
    return f'"{name}"'


def sqlite_version() -> str:
    return sqlite3.sqlite_version
