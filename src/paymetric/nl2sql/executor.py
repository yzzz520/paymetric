"""Stage 4 · execution, with one round of error-feedback repair.

The repair loop is deliberately narrow: it fires only on an *execution* error
(missing column, type mismatch) or a validation rejection of a grounded query,
and it feeds the database's own error text back to the generator. A question that
grounded to no metric never reaches this stage — it is refused in planning, which
is why the trap cases fail closed instead of producing plausible nonsense.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ..config import get_settings
from ..semantic.compiler import MetricCompiler, TimeWindow
from ..semantic.registry import MetricRegistry
from .planner import Planner, Plan, SqlGenerator, build_detail_query, compile_plan
from .retriever import Retriever
from .validator import SQLValidator

OK = "ok"
REJECTED = "rejected"
ERROR = "error"


@dataclass
class StageTrace:
    stage: str
    ok: bool
    elapsed_ms: float
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "ok": self.ok,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "detail": self.detail,
        }


@dataclass
class NLResult:
    question: str
    status: str
    sql: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    columns: list[str] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    error: str | None = None
    plan: dict[str, Any] | None = None
    stages: list[StageTrace] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    mode: str = "template"
    retries: int = 0
    rag: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == OK

    def as_dict(self, with_rows: bool = True) -> dict[str, Any]:
        d = {
            "question": self.question,
            "status": self.status,
            "mode": self.mode,
            "sql": self.sql,
            "params": dict(self.params),
            "columns": list(self.columns),
            "row_count": len(self.rows),
            "error": self.error,
            "plan": self.plan,
            "timings": {k: round(v, 3) for k, v in self.timings.items()},
            "stages": [s.as_dict() for s in self.stages],
            "retries": self.retries,
            "rag": self.rag,
        }
        if with_rows:
            d["rows"] = [list(r) for r in self.rows[:50]]
        return d


def detect_anchor(warehouse: Any) -> date:
    try:
        v = warehouse.scalar("SELECT MAX(event_date) FROM dwd_payment_attempt")
    except Exception:  # noqa: BLE001 - empty warehouse
        v = None
    if not v:
        return date.today()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


class NLQueryEngine:
    """The end-to-end pipeline: retrieve -> plan -> compile -> validate -> run."""

    def __init__(
        self,
        warehouse: Any,
        registry: MetricRegistry,
        anchor: date | None = None,
        max_rows: int | None = None,
        retriever: Retriever | None = None,
        generator: SqlGenerator | None = None,
        max_retries: int | None = None,
        grounder: Any | None = None,
    ) -> None:
        self.warehouse = warehouse
        self.registry = registry
        self.settings = get_settings()
        self.max_rows = max_rows or self.settings.max_rows
        self.anchor = anchor or detect_anchor(warehouse)
        self.retriever = retriever or Retriever(registry)
        self.planner = Planner(registry, self.anchor, self.max_rows, self.retriever)
        self.compiler = MetricCompiler(max_rows=self.max_rows)
        self.validator = SQLValidator(
            warehouse=warehouse, max_rows=self.max_rows
        )
        self.max_retries = self.settings.max_retries if max_retries is None else max_retries
        self._generator = generator
        #: optional knowledge grounder; when present every question is retrieved
        #: against the KB and its value filters are applied to the compiled SQL
        self.grounder = grounder
        #: last retrieval block, appended to fallback prompts (single-run state)
        self._rag_block = ""

    # -- helpers ---------------------------------------------------------
    def generator(self) -> SqlGenerator:
        if self._generator is None:
            self._generator = SqlGenerator(self.retriever.context_for_llm(self.warehouse))
        return self._generator

    @staticmethod
    def _param_aliases(params: dict[str, Any]) -> dict[str, Any]:
        """Bind common parameter spellings so LLM SQL selects don't fail on names."""
        out = dict(params)
        s = params.get("p_start")
        e = params.get("p_end")
        if s and e:
            out.update(
                start=s, end=e, date_start=s, date_end=e,
                start_date=s, end_date=e, p_prev_start=params.get("p_prev_start", s),
            )
        return out

    # -- main ------------------------------------------------------------
    def ask(self, question: str) -> NLResult:
        t_all = time.perf_counter()
        stages: list[StageTrace] = []
        timings: dict[str, float] = {}
        result = NLResult(question=question, status=ERROR)

        # 1. plan (retrieval happens inside and is timed there)
        t0 = time.perf_counter()
        plan = self.planner.plan(question)
        timings["plan"] = (time.perf_counter() - t0) * 1000
        result.plan = plan.as_dict()
        if plan.retrieval is not None:
            timings["retrieve"] = plan.retrieval.elapsed_ms
        stages.append(
            StageTrace("plan", plan.ok, timings["plan"], f"intent={plan.intent}")
        )
        if not plan.ok:
            result.status = REJECTED
            result.error = plan.reason
            result.mode = "rejected"
            timings["total"] = (time.perf_counter() - t_all) * 1000
            result.timings = timings
            result.stages = stages
            return result

        # 1b. knowledge grounding (only when a grounder is configured)
        if self.grounder is not None:
            t0 = time.perf_counter()
            try:
                ctx = self.grounder.ground(question)
                timings["retrieve_kb"] = ctx.latency_ms
                result.rag = ctx.as_dict()
                plan.extra_filters = list(ctx.filters)
                plan.rag_refs = ctx.refs
                self._rag_block = ctx.prompt_block(self.settings.rag_context_chars)
                for note in ctx.notes:
                    if note not in plan.notes:
                        plan.notes.append(note)
                result.plan = plan.as_dict()
                stages.append(
                    StageTrace(
                        "retrieve_kb", True, timings["retrieve_kb"],
                        f"method={ctx.method} filters={len(ctx.filters)} refs={len(ctx.refs)}",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - retrieval must not break querying
                timings["retrieve_kb"] = (time.perf_counter() - t0) * 1000
                stages.append(
                    StageTrace("retrieve_kb", False, timings["retrieve_kb"],
                               f"{type(exc).__name__}: {exc}")
                )

        # 2. compile (template-first)
        t0 = time.perf_counter()
        try:
            compiled = (
                build_detail_query(plan) if plan.intent == "detail" else compile_plan(plan, self.compiler)
            )
            sql = compiled.sql
            params = self._param_aliases(compiled.params)
            columns = compiled.columns
            mode = "template"
            compile_error: str | None = None
        except Exception as exc:  # noqa: BLE001 - falls through to the generator
            sql = ""
            params = {}
            columns = []
            mode = "llm"
            compile_error = f"{type(exc).__name__}: {exc}"
        timings["compile"] = (time.perf_counter() - t0) * 1000
        stages.append(StageTrace("compile", compile_error is None, timings["compile"], compile_error or "ok"))

        if compile_error is not None:
            sql, params, mode, ok = self._regenerate(question, plan, compile_error, stages, timings)
            if not ok:
                result.status = REJECTED
                result.error = compile_error
                result.mode = mode
                timings["total"] = (time.perf_counter() - t_all) * 1000
                result.timings = timings
                result.stages = stages
                return result

        # 3. validate
        t0 = time.perf_counter()
        v = self.validator.validate(sql)
        timings["validate"] = (time.perf_counter() - t0) * 1000
        stages.append(
            StageTrace("validate", v.ok, timings["validate"], "; ".join(v.reasons) or "ok")
        )
        if not v.ok:
            sql, params, mode, ok = self._regenerate(
                question, plan, "; ".join(v.reasons), stages, timings
            )
            if not ok:
                result.status = REJECTED
                result.error = "; ".join(v.reasons)
                result.mode = mode
                timings["total"] = (time.perf_counter() - t_all) * 1000
                result.timings = timings
                result.stages = stages
                return result
            v = self.validator.validate(sql)
            if not v.ok:
                result.status = REJECTED
                result.error = "; ".join(v.reasons)
                result.mode = mode
                timings["total"] = (time.perf_counter() - t_all) * 1000
                result.timings = timings
                result.stages = stages
                return result

        # 4. execute, with one error-feedback retry
        attempts = 0
        while True:
            t0 = time.perf_counter()
            try:
                qr = self.warehouse.query(v.sql, params, max_rows=self.max_rows)
                timings["execute"] = (time.perf_counter() - t0) * 1000
                stages.append(
                    StageTrace("execute", True, timings["execute"], f"rows={qr.row_count}")
                )
                result.status = OK
                result.sql = v.sql
                result.params = params
                result.columns = qr.columns or columns
                result.rows = qr.rows
                result.mode = mode
                result.retries = attempts
                break
            except Exception as exc:  # noqa: BLE001
                timings["execute"] = (time.perf_counter() - t0) * 1000
                stages.append(
                    StageTrace("execute", False, timings["execute"], f"{type(exc).__name__}: {exc}")
                )
                if attempts >= self.max_retries:
                    result.status = ERROR
                    result.error = f"{type(exc).__name__}: {exc}"
                    result.sql = v.sql
                    result.params = params
                    result.mode = mode
                    result.retries = attempts
                    break
                attempts += 1
                sql2, params2, mode2, ok = self._regenerate(
                    question, plan, str(exc), stages, timings
                )
                if not ok:
                    result.status = ERROR
                    result.error = f"{type(exc).__name__}: {exc}"
                    result.sql = v.sql
                    result.mode = mode2
                    result.retries = attempts
                    break
                v2 = self.validator.validate(sql2)
                if not v2.ok:
                    result.status = REJECTED
                    result.error = "; ".join(v2.reasons)
                    result.retries = attempts
                    break
                v, params, mode = v2, params2, mode2

        timings["total"] = (time.perf_counter() - t_all) * 1000
        result.timings = timings
        result.stages = stages
        return result

    def _regenerate(
        self,
        question: str,
        plan: Plan,
        error: str,
        stages: list[StageTrace],
        timings: dict[str, float],
    ) -> tuple[str, dict[str, Any], str, bool]:
        t0 = time.perf_counter()
        gen = self.generator()
        prompt = question
        if self._rag_block:
            prompt = (
                f"{question}\n\nRetrieved knowledge (cite it; apply its filters):\n"
                f"{self._rag_block}"
            )
        sql = gen.generate(prompt, error=error)
        timings["regenerate"] = (time.perf_counter() - t0) * 1000
        if not sql:
            stages.append(StageTrace("regenerate", False, timings["regenerate"], "generator returned no SQL"))
            return "", {}, gen.last_mode, False
        params = self._param_aliases(
            {"p_start": plan.window.start, "p_end": plan.window.end,
             "p_prev_start": plan.window.previous().start}
        )
        stages.append(
            StageTrace("regenerate", True, timings["regenerate"], f"mode={gen.last_mode}")
        )
        return sql, params, gen.last_mode, True


def ask(warehouse: Any, registry: MetricRegistry, question: str) -> NLResult:
    return NLQueryEngine(warehouse, registry).ask(question)


def run_sql(warehouse: Any, sql: str, params: dict[str, Any] | None = None) -> Any:
    return warehouse.query(sql, params or {})
