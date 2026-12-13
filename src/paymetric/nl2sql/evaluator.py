"""Stage 5 · evaluation.

The headline metric is **execution accuracy (EX)**: run the candidate SQL, run the
golden SQL, compare result *sets*. Not string similarity, not a judge model —
the same numbers or it is wrong.

Comparison rules, stated because they define the metric:

* the two result sets must have the same column count;
* rows are compared as an unordered multiset (a correct answer is not penalised
  for sorting differently), each row positionally;
* numerics compare with ``1e-6`` absolute tolerance, so a float re-association in
  a different but equivalent query does not count as an error;
* ``NULL`` equals only ``NULL``.

Two paths are measured side by side:

``semantic``
    retrieve -> plan -> compile from the metric DSL -> validate -> execute.

``baseline``
    a schema-stuffed stand-in: it reads the physical DDL only, guesses the
    aggregate from identifier keywords, and has no metric definitions, no business
    synonyms and no dimension vocabulary. It shares the time parser with the
    semantic path so that the comparison isolates *definition grounding* rather
    than date arithmetic. Without an API key this path is a deterministic rule
    engine, not a real LLM — docs/benchmark.md repeats that caveat next to the
    numbers.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..config import get_settings
from ..semantic.compiler import TimeWindow
from ..semantic.registry import MetricRegistry
from .executor import ERROR, OK, REJECTED, NLQueryEngine, NLResult, detect_anchor
from .planner import parse_time_window
from .validator import SQLValidator

TOL = 1e-6


# ---------------------------------------------------------------------------
# result-set comparison
# ---------------------------------------------------------------------------

def _norm_cell(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return round(float(v), 6)
    return str(v)


def _row_key(row: Sequence[Any]) -> tuple:
    return tuple(
        (0, "") if c is None else ((1, c) if isinstance(c, str) else (2, c))
        for c in (_norm_cell(v) for v in row)
    )


EQUAL = "equal"
SCALE_NORMALIZED = "scale_normalized"
DIFFERENT = "different"

#: Absolute tolerance allowed when the only difference is a percent conversion.
#: A ratio rounded to 2 decimals as a percentage moves the value by at most 0.005
#: on the 0-100 scale; anything larger is a real disagreement, not formatting.
SCALE_ABS_TOL = 0.0051

FAILURE_KINDS: tuple[str, ...] = (
    "definition",        # wrong table / missing exclusion / wrong denominator
    "grain",             # answered at a finer grain than asked (extra GROUP BY)
    "shape",             # projection differs (row-level vs scalar, column mismatch)
    "scale_only",        # numerically right modulo a percent conversion
    "trap_not_refused",  # a trap question was answered instead of refused
    "invalid_sql",       # SQL was refused by validator/planner on an answerable case
    "exec_error",        # SQL produced but failed to run
    "empty_reply",       # no SQL at all (prose or empty) on an answerable case
)


def _compare_rows(
    a: Sequence[Sequence[Any]],
    b: Sequence[Sequence[Any]],
    tol: float,
    scale_tol: float,
) -> tuple[bool, bool, str]:
    """Return (matches_strict, matches_with_scale, detail)."""
    if len(a) != len(b):
        return False, False, f"行数不同: {len(a)} vs {len(b)}"
    if not a and not b:
        return True, True, "both empty"
    widths = {len(r) for r in a} | {len(r) for r in b}
    if len(widths) != 1:
        return False, False, f"列数不一致: {sorted(widths)}"
    ra = sorted(tuple(_norm_cell(v) for v in row) for row in a)
    rb = sorted(tuple(_norm_cell(v) for v in row) for row in b)

    strict_ok = True
    scale_ok = True
    first_detail = ""
    for i, (x, y) in enumerate(zip(ra, rb)):
        for j, (cx, cy) in enumerate(zip(x, y)):
            if cx is None or cy is None:
                if cx is not cy:
                    strict_ok = scale_ok = False
                    first_detail = first_detail or f"第 {i} 行第 {j} 列 NULL 不匹配: {cx!r} vs {cy!r}"
                continue
            if isinstance(cx, float) and isinstance(cy, float):
                if abs(cx - cy) > tol:
                    strict_ok = False
                    if not first_detail:
                        first_detail = f"第 {i} 行第 {j} 列数值差 {abs(cx-cy):.6g} > {tol}: {cx} vs {cy}"
                    # allow exactly-one-side percent scaling within rounding
                    if not (abs(cx - cy * 100.0) <= scale_tol or abs(cx * 100.0 - cy) <= scale_tol):
                        scale_ok = False
            elif cx != cy:
                strict_ok = scale_ok = False
                first_detail = first_detail or f"第 {i} 行第 {j} 列不同: {cx!r} vs {cy!r}"
    if strict_ok:
        return True, True, "equal"
    if scale_ok:
        return False, True, "仅量纲差异（比例 vs 百分比）"
    return False, False, first_detail or "结果集不同"


def rows_equal(
    a: Sequence[Sequence[Any]],
    b: Sequence[Sequence[Any]],
    tol: float = TOL,
) -> tuple[bool, str]:
    """Strict comparison used by unit tests and by callers that want one verdict.

    Scale-normalised matches count as equal here so that a caller asking "is this
    the same number" is not misled by a percent conversion; use
    :func:`compare_results` when the distinction has to be reported separately.
    """
    strict, scaled, detail = _compare_rows(a, b, tol, SCALE_ABS_TOL)
    return (strict or scaled), detail


def compare_results(
    a: Sequence[Sequence[Any]],
    b: Sequence[Sequence[Any]],
    tol: float = TOL,
) -> tuple[str, str]:
    """Verdict for one arm: ``equal`` / ``scale_normalized`` / ``different``."""
    strict, scaled, detail = _compare_rows(a, b, tol, SCALE_ABS_TOL)
    if strict:
        return EQUAL, detail
    if scaled:
        return SCALE_NORMALIZED, detail
    return DIFFERENT, detail


def classify_failure(
    status: str,
    verdict: str,
    model_cols: int,
    golden_cols: int,
    case_type: str = "",
    had_sql: bool = False,
) -> str:
    """Label a failed case so the report can explain *why* it failed.

    Order matters. A refusal or a crash says nothing about reasoning quality, so it
    is classified before any numeric comparison. ``case_type="detail"`` forces the
    projection-mismatch label: a row-level question answered with a different column
    set is a *shape* error, not an over-grouping.
    """
    if status == "rejected":
        return "invalid_sql"
    if status == "refused_prose":
        return "empty_reply"
    if status == "error":
        return "exec_error" if had_sql else "empty_reply"
    if verdict == SCALE_NORMALIZED:
        return "scale_only"
    if model_cols != golden_cols:
        if case_type == "detail":
            return "shape"
        return "grain" if model_cols > golden_cols else "shape"
    return "definition"


# ---------------------------------------------------------------------------
# window specs
# ---------------------------------------------------------------------------

def window_for(spec: dict[str, Any], anchor: date) -> TimeWindow:
    kind = spec.get("kind")
    if kind == "day_offset":
        d = anchor - timedelta(days=int(spec.get("offset", 0)))
        return TimeWindow.of(d, d)
    if kind == "last_n":
        n = int(spec.get("n", 7))
        return TimeWindow.of(anchor - timedelta(days=n - 1), anchor)
    if kind == "iso":
        return TimeWindow.of(spec["start"], spec["end"])
    if kind == "last_month":
        first_this = anchor.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        return TimeWindow.of(last_prev.replace(day=1), last_prev)
    if kind == "last_week":
        monday = anchor - timedelta(days=anchor.weekday())
        start = monday - timedelta(days=7)
        return TimeWindow.of(start, start + timedelta(days=6))
    if kind == "month_to_date":
        return TimeWindow.of(anchor.replace(day=1), anchor)
    raise ValueError(f"unknown window spec: {spec}")


# ---------------------------------------------------------------------------
# per-case record
# ---------------------------------------------------------------------------

@dataclass
class CaseOutcome:
    case_id: str
    question: str
    type: str
    difficulty: str
    path: str
    status: str
    expect: str
    passed: bool
    valid_sql: bool
    retrieval_hit: bool | None
    detail: str = ""
    sql: str | None = None
    elapsed_ms: float = 0.0
    timings: dict[str, float] = field(default_factory=dict)
    verdict: str = DIFFERENT
    passed_normalized: bool = False
    failure_kind: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.case_id,
            "question": self.question,
            "type": self.type,
            "difficulty": self.difficulty,
            "path": self.path,
            "status": self.status,
            "expect": self.expect,
            "passed": self.passed,
            "passed_normalized": self.passed_normalized,
            "verdict": self.verdict,
            "failure_kind": self.failure_kind,
            "valid_sql": self.valid_sql,
            "retrieval_hit": self.retrieval_hit,
            "detail": self.detail,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


@dataclass
class PathResult:
    name: str
    outcomes: list[CaseOutcome] = field(default_factory=list)

    # -- aggregates ------------------------------------------------------
    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def passed(self) -> int:
        """Strict passes only (numbers equal without any rescaling)."""
        return sum(1 for o in self.outcomes if o.passed)

    @property
    def passed_normalized(self) -> int:
        """Passes once a pure percent/ratio conversion is forgiven."""
        return sum(1 for o in self.outcomes if o.passed_normalized)

    @property
    def ex(self) -> float:
        return self.passed / self.total if self.total else 0.0

    @property
    def ex_normalized(self) -> float:
        return self.passed_normalized / self.total if self.total else 0.0

    def failure_taxonomy(self) -> dict[str, dict[str, Any]]:
        """Why did the failing cases fail — counts and share, per kind."""
        failed = [o for o in self.outcomes if not o.passed]
        total_failed = len(failed) or 1
        out: dict[str, dict[str, Any]] = {}
        for kind in FAILURE_KINDS:
            n = sum(1 for o in failed if (o.failure_kind or "definition") == kind)
            out[kind] = {
                "count": n,
                "share_of_failures": round(n / total_failed, 4),
                "share_of_all": round(n / max(1, self.total), 4),
            }
        return out

    @property
    def valid_sql_rate(self) -> float:
        """Share of all cases that ended with an executable statement.

        Trap cases legitimately end without SQL (that is the correct outcome), so
        the headline figure is reported alongside the answerable-only rate rather
        than being quietly redefined.
        """
        if not self.outcomes:
            return 0.0
        return sum(1 for o in self.outcomes if o.valid_sql) / self.total

    @property
    def valid_sql_rate_answerable(self) -> float:
        answerable = [o for o in self.outcomes if o.expect != "reject"]
        if not answerable:
            return 0.0
        return sum(1 for o in answerable if o.valid_sql) / len(answerable)

    @property
    def retrieval_hit_rate(self) -> float:
        scored = [o for o in self.outcomes if o.retrieval_hit is not None]
        if not scored:
            return 0.0
        return sum(1 for o in scored if o.retrieval_hit) / len(scored)

    def avg_stage_ms(self) -> dict[str, float]:
        agg: dict[str, list[float]] = {}
        for o in self.outcomes:
            for k, v in o.timings.items():
                agg.setdefault(k, []).append(v)
        return {k: round(sum(v) / len(v), 3) for k, v in sorted(agg.items()) if v}

    def by_type(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for o in self.outcomes:
            bucket = out.setdefault(o.type, {"total": 0, "passed": 0})
            bucket["total"] += 1
            bucket["passed"] += 1 if o.passed else 0
        for b in out.values():
            b["ex"] = round(b["passed"] / b["total"], 4) if b["total"] else 0.0
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.name,
            "total": self.total,
            "passed": self.passed,
            "passed_normalized": self.passed_normalized,
            "ex": round(self.ex, 4),
            "ex_normalized": round(self.ex_normalized, 4),
            "valid_sql_rate": round(self.valid_sql_rate, 4),
            "valid_sql_rate_answerable": round(self.valid_sql_rate_answerable, 4),
            "retrieval_hit_rate": round(self.retrieval_hit_rate, 4),
            "avg_stage_ms": self.avg_stage_ms(),
            "by_type": self.by_type(),
            "failure_taxonomy": self.failure_taxonomy(),
            "failures": [o.as_dict() for o in self.outcomes if not o.passed],
        }


# ---------------------------------------------------------------------------
# baseline generator (schema-only stand-in)
# ---------------------------------------------------------------------------

_EN_COLUMN_HINTS: dict[str, str] = {
    "success": "is_success",
    "refund": "has_refund",
    "chargeback": "is_chargeback",
    "recon": "has_recon_diff",
    "latency": "latency_ms",
    "cost": "cost_usd",
    "revenue": "net_revenue_usd",
    "amount": "amount_usd",
}

_EN_DIM_HINTS: tuple[str, ...] = (
    "country", "channel", "card_scheme", "merchant_id", "industry", "currency",
)


@dataclass
class BaselineAnswer:
    sql: str | None
    table: str | None
    reason: str = ""


class SchemaStuffedBaseline:
    """No registry, no synonyms, no metric definitions — only the DDL text."""

    def __init__(self, warehouse: Any, anchor: date, max_rows: int = 1000) -> None:
        self.warehouse = warehouse
        self.anchor = anchor
        self.max_rows = max_rows
        self.schema = self._read_schema()
        self.validator = SQLValidator(warehouse=warehouse, max_rows=max_rows)

    def _read_schema(self) -> dict[str, list[str]]:
        objs = self.warehouse.objects()
        out: dict[str, list[str]] = {}
        for name in objs.get("table", []) + objs.get("view", []):
            if name.startswith("seed_") or name.startswith("sqlite_"):
                continue
            out[name] = self.warehouse.column_names(name)
        return out

    def _pick_table(self, question: str) -> tuple[str | None, str]:
        q = question.lower()
        best: tuple[str, str] | None = None
        best_hits = 0
        for table, cols in self.schema.items():
            hits = 0
            if table.lower() in q:
                hits += 3
            for col in cols:
                if col.lower() in q:
                    hits += 2
            for token, col in _EN_COLUMN_HINTS.items():
                if token in q and col in cols:
                    hits += 1
            if hits > best_hits:
                best_hits = hits
                best = (table, "")
        if best is not None:
            return best[0], f"identifier overlap score {best_hits}"
        # no signal: a schema-stuffed model picks the widest table it saw first
        if "dwd_payment_attempt" in self.schema:
            return "dwd_payment_attempt", "fallback to widest fact table"
        return (next(iter(self.schema)) if self.schema else None), "fallback: first table"

    def answer(self, question: str) -> BaselineAnswer:
        tparse = parse_time_window(question, self.anchor)
        table, why = self._pick_table(question)
        if table is None:
            return BaselineAnswer(None, None, "no table matched")
        cols = self.schema.get(table, [])
        q = question.lower()

        time_col = "event_date" if "event_date" in cols else None
        if time_col is None:
            return BaselineAnswer(None, table, "no time column")

        agg = "COUNT(*)"
        rate_like = bool(re.search(r"率|rate|ratio|比例", q))
        hit_col = None
        for token, col in _EN_COLUMN_HINTS.items():
            if token in q and col in cols:
                hit_col = col
                break
        if hit_col is not None:
            agg = f"AVG(CAST({hit_col} AS REAL))" if rate_like else f"SUM({hit_col})"
        elif rate_like and "is_success" in cols:
            agg = "AVG(CAST(is_success AS REAL))"

        dims = [d for d in _EN_DIM_HINTS if d in q and d in cols]
        select = ", ".join([*dims, f"{agg} AS value"])
        group = f" GROUP BY {', '.join(dims)}" if dims else ""
        sql = (
            f"SELECT {select} FROM {table} "
            f"WHERE {time_col} BETWEEN :p_start AND :p_end{group} LIMIT {self.max_rows}"
        )
        return BaselineAnswer(sql, table, why)


# ---------------------------------------------------------------------------
# evaluator
# ---------------------------------------------------------------------------

class Evaluator:
    def __init__(
        self,
        warehouse: Any,
        registry: MetricRegistry,
        cases_path: str | Path | None = None,
        anchor: date | None = None,
    ) -> None:
        self.warehouse = warehouse
        self.registry = registry
        self.cases_path = Path(cases_path) if cases_path else get_settings().evals_path
        self.anchor = anchor or detect_anchor(warehouse)
        self.engine = NLQueryEngine(warehouse, registry, anchor=self.anchor)
        self.baseline = SchemaStuffedBaseline(warehouse, self.anchor)
        self.validator = self.baseline.validator
        self.cases: list[dict[str, Any]] = self._load()

    def _load(self) -> list[dict[str, Any]]:
        raw = json.loads(self.cases_path.read_text(encoding="utf-8"))
        return raw["cases"] if isinstance(raw, dict) else raw

    # -- golden execution -------------------------------------------------
    def _golden_rows(self, case: dict[str, Any], window: TimeWindow) -> tuple[list[tuple], str | None]:
        gsql = case.get("golden_sql")
        if not gsql:
            return [], None
        params = {
            "p_start": window.start,
            "p_end": window.end,
            "p_prev_start": window.previous().start,
            "p_prev_end": window.previous().end,
        }
        try:
            qr = self.warehouse.query(gsql, params, max_rows=100_000)
            return qr.rows, None
        except Exception as exc:  # noqa: BLE001
            return [], f"golden failed: {type(exc).__name__}: {exc}"

    # -- paths ------------------------------------------------------------
    def run_semantic(self) -> PathResult:
        pr = PathResult("semantic")
        for case in self.cases:
            pr.outcomes.append(self._run_case_semantic(case))
        return pr

    def _run_case_semantic(self, case: dict[str, Any]) -> CaseOutcome:
        t0 = time.perf_counter()
        res: NLResult = self.engine.ask(case["question"])
        elapsed = (time.perf_counter() - t0) * 1000
        expect = case.get("expect", "answer")
        window = window_for(case["window"], self.anchor)
        valid_sql = bool(res.sql) and self.engine.validator.validate(res.sql).ok
        hit = self._retrieval_hit(case, res)
        verdict = DIFFERENT
        passed = passed_norm = False
        failure_kind = ""
        model_cols = golden_cols = 0

        if expect == "reject":
            passed = passed_norm = res.status == REJECTED
            detail = "正确拒绝" if passed else f"应拒绝但返回 {res.status}"
            verdict = EQUAL if passed else DIFFERENT
            failure_kind = "" if passed else "invalid_sql"
        else:
            if res.status != OK:
                detail = f"未产出可执行 SQL（{res.status}: {res.error}）"
            else:
                gold, gerr = self._golden_rows(case, window)
                if gerr:
                    detail = gerr
                else:
                    rows = [tuple(r) for r in res.rows]
                    verdict, detail = compare_results(rows, gold)
                    passed = verdict == EQUAL
                    passed_norm = verdict in (EQUAL, SCALE_NORMALIZED)
                    model_cols = len(rows[0]) if rows else 0
                    golden_cols = len(gold[0]) if gold else 0
            if not passed:
                failure_kind = classify_failure(res.status, verdict, model_cols, golden_cols)

        return CaseOutcome(
            case_id=case["id"],
            question=case["question"],
            type=case.get("type", "unknown"),
            difficulty=case.get("difficulty", "unknown"),
            path="semantic",
            status=res.status,
            expect=expect,
            passed=passed,
            passed_normalized=passed_norm,
            verdict=verdict,
            failure_kind=failure_kind,
            valid_sql=valid_sql,
            retrieval_hit=hit,
            detail=detail,
            sql=res.sql,
            elapsed_ms=elapsed,
            timings=res.timings,
        )

    def _retrieval_hit(self, case: dict[str, Any], res: NLResult) -> bool | None:
        expected = case.get("expected_metric")
        if not expected:
            return None
        plan = res.plan or {}
        got = plan.get("metric")
        return got == expected

    def run_baseline(self) -> PathResult:
        pr = PathResult("baseline")
        for case in self.cases:
            pr.outcomes.append(self._run_case_baseline(case))
        return pr

    def _run_case_baseline(self, case: dict[str, Any]) -> CaseOutcome:
        t0 = time.perf_counter()
        expect = case.get("expect", "answer")
        window = window_for(case["window"], self.anchor)
        answer = self.baseline.answer(case["question"])
        elapsed = (time.perf_counter() - t0) * 1000
        status = REJECTED
        valid_sql = False
        passed = False
        detail = answer.reason
        rows: list[tuple] = []
        if answer.sql:
            v = self.validator.validate(answer.sql)
            if v.ok:
                valid_sql = True
                try:
                    qr = self.warehouse.query(
                        v.sql,
                        {"p_start": window.start, "p_end": window.end},
                        max_rows=100_000,
                    )
                    rows = [tuple(r) for r in qr.rows]
                    status = OK
                except Exception as exc:  # noqa: BLE001
                    status = ERROR
                    detail = f"{type(exc).__name__}: {exc}"
            else:
                detail = "; ".join(v.reasons)
        if expect == "reject":
            passed = status != OK
            detail = detail if passed else "baseline 未拒绝非法请求"
        elif status == OK:
            gold, gerr = self._golden_rows(case, window)
            if gerr:
                detail = gerr
            else:
                same, why = rows_equal(rows, gold)
                passed = same
                detail = why
        else:
            detail = detail or "baseline produced no valid SQL"
        return CaseOutcome(
            case_id=case["id"],
            question=case["question"],
            type=case.get("type", "unknown"),
            difficulty=case.get("difficulty", "unknown"),
            path="baseline",
            status=status,
            expect=expect,
            passed=passed,
            valid_sql=valid_sql,
            retrieval_hit=None,
            detail=detail,
            sql=answer.sql,
            elapsed_ms=elapsed,
            timings={"total": elapsed},
        )

    # -- report ------------------------------------------------------------
    def compare(self) -> dict[str, Any]:
        sem = self.run_semantic()
        base = self.run_baseline()
        return {
            "anchor": self.anchor.isoformat(),
            "cases": len(self.cases),
            "semantic": sem.as_dict(),
            "baseline": base.as_dict(),
            "delta": {
                "ex_gain": round(sem.ex - base.ex, 4),
                "ex_gain_points": round((sem.ex - base.ex) * 100, 2),
                "valid_sql_gain": round(sem.valid_sql_rate - base.valid_sql_rate, 4),
            },
            "meta": {
                "llm_enabled": get_settings().llm_enabled,
                "baseline_kind": "schema-stuffed rule stand-in (no metric definitions)",
                "tolerance": TOL,
            },
        }


def render_markdown(report: dict[str, Any]) -> str:
    sem = report["semantic"]
    base = report["baseline"]
    lines = [
        "| 路径 | 用例 | 通过 | EX | 有效 SQL 率 | 检索命中率 |",
        "|---|---|---|---|---|---|",
        f"| 语义层 grounding | {sem['total']} | {sem['passed']} | {sem['ex']*100:.2f}% | "
        f"{sem['valid_sql_rate']*100:.2f}% ({sem['valid_sql_rate_answerable']*100:.2f}% 可答用例) | "
        f"{sem['retrieval_hit_rate']*100:.2f}% |",
        f"| baseline（schema 直塞） | {base['total']} | {base['passed']} | {base['ex']*100:.2f}% | "
        f"{base['valid_sql_rate']*100:.2f}% | n/a |",
        "",
        f"EX 增益 {report['delta']['ex_gain_points']:.2f} 个百分点。",
        "",
        "| 题型 | 语义层 EX | baseline EX |",
        "|---|---|---|",
    ]
    for t, b in sem["by_type"].items():
        bb = base["by_type"].get(t, {"ex": 0.0})
        lines.append(f"| {t} | {b['ex']*100:.2f}% ({b['passed']}/{b['total']}) | {bb['ex']*100:.2f}% ({bb.get('passed',0)}/{bb['total']}) |")
    if sem["avg_stage_ms"]:
        lines.append("")
        lines.append("阶段平均耗时（语义层路径, ms）: " + ", ".join(f"{k}={v}" for k, v in sem["avg_stage_ms"].items()))
    return "\n".join(lines)


def run_eval(
    warehouse: Any,
    registry: MetricRegistry,
    cases_path: str | Path | None = None,
    anchor: date | None = None,
) -> dict[str, Any]:
    return Evaluator(warehouse, registry, cases_path, anchor).compare()
