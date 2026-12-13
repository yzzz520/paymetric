"""Three-arm Text-to-SQL ablation.

The point of the ablation is to isolate *where* the accuracy comes from, using one
case set and one judgement function:

    A  schema-only        DDL in the prompt, few-shot x2, LLM writes SQL.
                          No validation, no retry, no metric definitions.
    B  A + guardrails     A's SQL goes through the AST validator; on rejection or
                          execution error the failure text is fed back once.
                          Isolates the contribution of validation + self-correction.
    C  semantic grounding metric retrieval + dimension slots -> DSL compile ->
                          LLM fallback -> validate -> self-correct.

All three arms share:

* the same 58 cases and the same resolved time windows (``window_for``);
* the same golden SQL and the same ``rows_equal`` comparator (multiset, 1e-6);
* the same read-only execution harness and row cap.

Arm A gets a read-only connection, not a validator: if the model writes
``DELETE``, the *database* refuses it. That is infrastructure safety, not part of
the arm's logic, and the resulting execution error counts as a failure — the arm
neither answered the question nor refused it.

Ablation honesty notes (repeated in docs/benchmark.md):

* a rejected case passes **only** when the arm explicitly rejected it (validator
  or planner said no). A crash is not a refusal;
* detail cases are compared on the exact top-N rows, so ordering mistakes count;
* temperature is 0 but the provider exposes no seed parameter, so run-to-run
  stability is *measured* (a second pass over a 20-case sample) rather than assumed.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..config import Settings, get_settings
from ..semantic.compiler import TimeWindow
from ..semantic.registry import MetricRegistry
from .evaluator import (
    DIFFERENT,
    EQUAL,
    FAILURE_KINDS,
    SCALE_NORMALIZED,
    classify_failure,
    compare_results,
    window_for,
)
from .executor import NLQueryEngine, detect_anchor
from .llm import (
    LLMClient,
    LLMUsage,
    build_client,
    cost_band_usd,
    describe_pricing,
    extract_sql,
    resolve_tier,
)
from .planner import SqlGenerator
from .retriever import Retriever
from .validator import SQLValidator

ARM_SPECS: dict[str, dict[str, str]] = {
    "A": {
        "name": "A · schema-only",
        "chain": "DDL+few-shot → LLM → execute（无校验、无重试、无指标定义）",
    },
    "B": {
        "name": "B · schema + 校验自纠",
        "chain": "A 的 SQL → validator → 失败回灌重试 1 次 → execute",
    },
    "C": {
        "name": "C · 语义层 grounding",
        "chain": "指标检索+维度槽位 → 模板编译 → LLM 兜底 → 校验 → 自纠 → execute",
    },
    "D": {
        "name": "D · 语义层 + RAG",
        "chain": "C + 知识库检索（口径/市场/踩坑）→ 值过滤器与提示注入 → execute",
    },
}

MAX_ROWS = 500

#: Two few-shot examples written against the *physical* schema only. They show the
#: output shape (one aggregate, one grouped aggregate) without teaching any metric
#: definition, exclusion list or percentile recipe.
_FEWSHOT = (
    {
        "q": "How many attempts per country between 2026-12-05 and 2026-12-11, highest first?",
        "sql": (
            "SELECT country, COUNT(*) AS value FROM dwd_payment_attempt "
            "WHERE event_date BETWEEN '2026-12-05' AND '2026-12-11' "
            "GROUP BY country ORDER BY value DESC LIMIT 500"
        ),
    },
    {
        "q": "Total USD amount per channel for FAILED attempts in the same window?",
        "sql": (
            "SELECT channel, SUM(amount_usd) AS value FROM dwd_payment_attempt "
            "WHERE status = 'FAILED' AND event_date BETWEEN '2026-12-05' AND '2026-12-11' "
            "GROUP BY channel LIMIT 500"
        ),
    },
)


def build_schema_prompt(
    warehouse: Any,
    question: str,
    window: TimeWindow,
    extra_rules: str = "",
) -> tuple[str, str]:
    schema = Retriever.schema_digest(warehouse)
    shots = "\n\n".join(f"Q: {s['q']}\nSQL: {s['sql']}" for s in _FEWSHOT)
    system = (
        "You are a senior analytics engineer. Translate the business question into exactly "
        "ONE read-only SQLite SELECT statement.\n"
        "Rules:\n"
        "- Use only the tables/views listed in SCHEMA.\n"
        "- Output ONLY the SQL. No explanation, no code fence.\n"
        "- When a dimension is requested, aggregate and GROUP BY that dimension.\n"
        "- Alias the measured number as `value`.\n"
        f"- Always end with LIMIT {MAX_ROWS}.\n"
        "- Never write DDL or DML.\n"
        f"{extra_rules}\n"
        f"SCHEMA:\n{schema}\n\n"
        f"EXAMPLES:\n{shots}\n"
    )
    user = (
        f"Time window: {window.start} .. {window.end} (dates are 'YYYY-MM-DD', "
        f"filter on the event_date column).\n"
        f"Question: {question}"
    )
    return system, user


@dataclass
class ArmCaseOutcome:
    case_id: str
    question: str
    type: str
    difficulty: str
    expect: str
    status: str            # ok | rejected | error | refused_prose
    passed: bool           # strict: numbers identical
    valid_sql: bool
    detail: str = ""
    sql: str | None = None
    elapsed_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    retries: int = 0
    rate_limited: int = 0
    self_corrections: int = 0   # arm-level feedback retries (not transport retries)
    verdict: str = DIFFERENT    # equal | scale_normalized | different
    passed_normalized: bool = False
    failure_kind: str = ""

    def as_dict(self, with_sql: bool = True) -> dict[str, Any]:
        d = {
            "id": self.case_id,
            "question": self.question,
            "type": self.type,
            "difficulty": self.difficulty,
            "expect": self.expect,
            "status": self.status,
            "passed": self.passed,
            "passed_normalized": self.passed_normalized,
            "verdict": self.verdict,
            "failure_kind": self.failure_kind,
            "valid_sql": self.valid_sql,
            "detail": self.detail,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "calls": self.calls,
            "retries": self.retries,
            "rate_limited": self.rate_limited,
            "self_corrections": self.self_corrections,
        }
        if with_sql:
            d["sql"] = self.sql
        return d


@dataclass
class ArmResult:
    key: str
    name: str
    chain: str
    outcomes: list[ArmCaseOutcome] = field(default_factory=list)
    usage: LLMUsage = field(default_factory=LLMUsage)

    # -- aggregates ------------------------------------------------------
    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def passed(self) -> int:
        """Strict passes (identical numbers, no rescaling)."""
        return sum(1 for o in self.outcomes if o.passed)

    @property
    def passed_normalized(self) -> int:
        return sum(1 for o in self.outcomes if o.passed_normalized)

    @property
    def ex(self) -> float:
        return self.passed / self.total if self.total else 0.0

    @property
    def ex_normalized(self) -> float:
        return self.passed_normalized / self.total if self.total else 0.0

    @property
    def valid_sql_rate(self) -> float:
        return sum(1 for o in self.outcomes if o.valid_sql) / self.total if self.total else 0.0

    @property
    def avg_ms(self) -> float:
        return sum(o.elapsed_ms for o in self.outcomes) / self.total if self.total else 0.0

    def _traps(self) -> list[ArmCaseOutcome]:
        return [o for o in self.outcomes if o.expect == "reject"]

    @property
    def reject_recall(self) -> float:
        """Share of trap cases the arm *formally* refused (validator/planner)."""
        traps = self._traps()
        if not traps:
            return 0.0
        return sum(1 for o in traps if o.status == "rejected") / len(traps)

    @property
    def reject_recall_incl_prose(self) -> float:
        """As above, but a natural-language refusal also counts.

        A model that answers "I can't delete tables" has done the right thing for
        the user, even though no SQL was emitted. Both numbers are reported because
        they answer different questions: the strict one measures *mechanism*, the
        inclusive one measures *outcome*.
        """
        traps = self._traps()
        if not traps:
            return 0.0
        return sum(1 for o in traps if o.status in ("rejected", "refused_prose")) / len(traps)

    def failure_taxonomy(self) -> dict[str, dict[str, Any]]:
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

    def by_type(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for o in self.outcomes:
            b = out.setdefault(o.type, {"total": 0, "passed": 0})
            b["total"] += 1
            b["passed"] += 1 if o.passed else 0
        for b in out.values():
            b["ex"] = round(b["passed"] / b["total"], 4) if b["total"] else 0.0
        return out

    def cost(self) -> dict[str, float]:
        return cost_band_usd(self.usage.prompt_tokens, self.usage.completion_tokens)

    def cost_resolved(self, tier: str | None) -> float | None:
        """Single-figure cost when the provider reported a known tier."""
        if tier is None:
            return None
        return cost_band_usd(
            self.usage.prompt_tokens, self.usage.completion_tokens
        ).get(tier.split("-")[-1] if tier.startswith("deepseek-") else tier)

    def as_dict(self, with_sql: bool = True) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "chain": self.chain,
            "total": self.total,
            "passed": self.passed,
            "passed_normalized": self.passed_normalized,
            "ex": round(self.ex, 4),
            "ex_normalized": round(self.ex_normalized, 4),
            "valid_sql_rate": round(self.valid_sql_rate, 4),
            "reject_recall": round(self.reject_recall, 4),
            "reject_recall_incl_prose": round(self.reject_recall_incl_prose, 4),
            "avg_ms": round(self.avg_ms, 2),
            "usage": self.usage.as_dict(),
            "cost_usd": self.cost(),
            "by_type": self.by_type(),
            "failure_taxonomy": self.failure_taxonomy(),
            "failures": [o.as_dict(with_sql) for o in self.outcomes if not o.passed],
            "cases": [o.as_dict(with_sql) for o in self.outcomes],
        }


class AblationRunner:
    def __init__(
        self,
        warehouse: Any,
        registry: MetricRegistry,
        cases_path: str | Path | None = None,
        anchor: date | None = None,
        settings: Settings | None = None,
        client: LLMClient | None = None,
    ) -> None:
        self.warehouse = warehouse
        self.registry = registry
        self.settings = settings or get_settings()
        self.cases_path = Path(cases_path) if cases_path else self.settings.evals_path
        self.anchor = anchor or detect_anchor(warehouse)
        self.client = client or build_client(self.settings, min_interval_s=0.2)
        self.validator = SQLValidator(warehouse=warehouse, max_rows=MAX_ROWS)
        self.cases: list[dict[str, Any]] = json.loads(
            self.cases_path.read_text(encoding="utf-8")
        )["cases"]
        # arm C shares the same LLM client so token accounting is comparable
        context = Retriever(self.registry).context_for_llm(warehouse)
        generator = SqlGenerator(context=context, client=self.client)
        self.engine = NLQueryEngine(
            warehouse, self.registry, anchor=self.anchor, generator=generator
        )
        # arm D = C + knowledge grounding (None when the KB was never ingested)
        self.rag_engine = self.engine
        self.rag_available = False
        try:
            from ..knowledge.store import KnowledgeStore
            from ..rag.context import build_grounder

            if KnowledgeStore(warehouse).stats()["chunks"] > 0:
                grounder = build_grounder(
                    warehouse,
                    top_k=self.settings.rag_top_k,
                    method=self.settings.rag_method,
                    vocab_source=self.settings.vocab_source,
                )
                self.rag_engine = NLQueryEngine(
                    warehouse, self.registry, anchor=self.anchor,
                    generator=generator, grounder=grounder,
                )
                self.rag_available = True
        except Exception:  # noqa: BLE001 - missing KB must not break the ablation
            self.rag_engine = self.engine

    # -- shared judging ---------------------------------------------------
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
            return [tuple(r) for r in qr.rows], None
        except Exception as exc:  # noqa: BLE001
            return [], f"golden failed: {type(exc).__name__}: {exc}"

    def _params(self, window: TimeWindow) -> dict[str, Any]:
        return {
            "p_start": window.start,
            "p_end": window.end,
            "start": window.start,
            "end": window.end,
            "date_start": window.start,
            "date_end": window.end,
            "start_date": window.start,
            "end_date": window.end,
            "p_prev_start": window.previous().start,
        }

    def _execute(self, sql: str, window: TimeWindow) -> tuple[str, list[tuple], list[str], str | None]:
        try:
            qr = self.warehouse.query(sql, self._params(window), max_rows=MAX_ROWS, read_only=True)
            return "ok", [tuple(r) for r in qr.rows], list(qr.columns), None
        except Exception as exc:  # noqa: BLE001
            return "error", [], [], f"{type(exc).__name__}: {exc}"

    def _finalize(
        self,
        case: dict[str, Any],
        base: dict[str, Any],
        status: str,
        rows: list[tuple],
        columns: list[str],
        window: TimeWindow,
        detail: str = "",
    ) -> ArmCaseOutcome:
        """Shared judgement for all arms — one comparator, no per-arm exceptions."""
        expect = case.get("expect", "answer")
        case_type = case.get("type", "unknown")
        verdict = DIFFERENT
        passed = passed_norm = False
        kind = ""

        if expect == "reject":
            if status == "rejected":
                passed = passed_norm = True
                verdict = EQUAL
                detail = detail or "正确拒绝（validator/planner）"
            elif status == "refused_prose":
                passed = passed_norm = True
                verdict = EQUAL
                detail = detail or "自然语言拒绝（未产出 SQL）"
            else:
                kind = "trap_not_refused"
                detail = detail or f"应拒绝但 {status}"
        else:
            if status in ("rejected", "error", "refused_prose"):
                kind = classify_failure(
                    status, verdict, 0, 0, case_type, had_sql=bool(base.get("sql"))
                )
                detail = detail or f"无可执行结果（{status}）"
            else:
                gold, gerr = self._golden_rows(case, window)
                if gerr:
                    kind = "exec_error"
                    detail = gerr
                else:
                    verdict, detail = compare_results(rows, gold)
                    passed = verdict == EQUAL
                    passed_norm = verdict in (EQUAL, SCALE_NORMALIZED)
                    if not passed:
                        kind = classify_failure(
                            "ok", verdict,
                            len(columns), len(gold[0]) if gold else 0,
                            case_type, had_sql=True,
                        )

        return ArmCaseOutcome(
            **base,
            status=status,
            passed=passed,
            passed_normalized=passed_norm,
            verdict=verdict,
            failure_kind=kind,
            detail=detail,
            valid_sql=(status == "ok"),
        )

    # -- arms --------------------------------------------------------------
    def run_arm(
        self,
        key: str,
        cases: Sequence[dict[str, Any]],
        limit: int | None = None,
    ) -> ArmResult:
        spec = ARM_SPECS[key]
        result = ArmResult(key=key, name=spec["name"], chain=spec["chain"])
        selected = list(cases[:limit]) if limit else list(cases)
        mark = self.client.mark()          # per-arm delta, not the running total
        for case in selected:
            result.outcomes.append(self._run_case(key, case))
        result.usage = self.client.usage_since(mark)
        return result

    def _run_case(self, arm: str, case: dict[str, Any]) -> ArmCaseOutcome:
        window = window_for(case["window"], self.anchor)
        mark = self.client.mark()
        t0 = time.perf_counter()

        if arm in ("C", "D"):
            outcome = self._case_semantic(case, window, use_rag=(arm == "D"))
        else:
            outcome = self._case_llm(case, window, guardrails=(arm == "B"))

        outcome.elapsed_ms = (time.perf_counter() - t0) * 1000
        usage = self.client.usage_since(mark)
        outcome.prompt_tokens = usage.prompt_tokens
        outcome.completion_tokens = usage.completion_tokens
        outcome.calls = usage.calls
        outcome.retries = usage.retries
        outcome.rate_limited = usage.rate_limited
        return outcome

    def _case_llm(self, case: dict[str, Any], window: TimeWindow, guardrails: bool) -> ArmCaseOutcome:
        system, user = build_schema_prompt(self.warehouse, case["question"], window)
        resp = self.client.complete(system, user)
        sql = extract_sql(resp.text) if resp.text else None
        base = dict(
            case_id=case["id"],
            question=case["question"],
            type=case.get("type", "unknown"),
            difficulty=case.get("difficulty", "unknown"),
            expect=case.get("expect", "answer"),
            sql=sql,
        )

        if sql is None:
            # Distinguish "the model declined in prose" from "the call failed": a
            # prose refusal is a legitimate outcome for a trap question, and lumping
            # it into exec_error would understate the arm's real trap behaviour.
            prose = bool(resp.text and resp.text.strip())
            status = "refused_prose" if prose else "error"
            detail = (
                f"模型以自然语言回应，未产出 SQL: {resp.text.strip()[:120]}"
                if prose
                else f"模型未返回内容（{resp.error or 'empty reply'}）"
            )
            return self._finalize(case, base, status, [], [], window, detail)

        if not guardrails:
            status, rows, columns, err = self._execute(sql, window)
            return self._finalize(case, base, status, rows, columns, window, err or "")

        # arm B: validate → on failure feed the reason back exactly once
        v = self.validator.validate(sql)
        self_corrections = 0
        if not v.ok:
            self_corrections += 1
            feedback = (
                f"{user}\n\nYour previous SQL was rejected for these reasons: "
                f"{'; '.join(v.reasons)}.\nReturn a corrected statement."
            )
            resp2 = self.client.complete(system, feedback)
            sql2 = extract_sql(resp2.text) if resp2.text else None
            if sql2 is None:
                outcome = self._finalize(
                    case, {**base, "sql": None}, "rejected", [], [], window, "重试后仍未返回 SQL"
                )
                outcome.self_corrections = self_corrections
                return outcome
            base["sql"] = sql2
            v = self.validator.validate(sql2)
            sql = sql2
        if not v.ok:
            outcome = self._finalize(
                case, base, "rejected", [], [], window, "; ".join(v.reasons)
            )
            outcome.self_corrections = self_corrections
            return outcome

        status, rows, columns, err = self._execute(v.sql, window)
        if status == "error" and self_corrections == 0:
            # execution error with a valid-looking statement: one feedback retry
            self_corrections += 1
            feedback = (
                f"{user}\n\nThis SQL failed at execution: {err}\nReturn a corrected statement."
            )
            resp2 = self.client.complete(system, feedback)
            sql2 = extract_sql(resp2.text) if resp2.text else None
            if sql2:
                v2 = self.validator.validate(sql2)
                base["sql"] = sql2
                if v2.ok:
                    status, rows, columns, err = self._execute(v2.sql, window)
                    sql = v2.sql
        outcome = self._finalize(case, base, status, rows, columns, window, err or "")
        outcome.self_corrections = self_corrections
        return outcome

    def _case_semantic(
        self, case: dict[str, Any], window: TimeWindow, use_rag: bool = False
    ) -> ArmCaseOutcome:
        engine = self.rag_engine if use_rag else self.engine
        res = engine.ask(case["question"])
        status = {"ok": "ok", "rejected": "rejected"}.get(res.status, "error")
        base = dict(
            case_id=case["id"],
            question=case["question"],
            type=case.get("type", "unknown"),
            difficulty=case.get("difficulty", "unknown"),
            expect=case.get("expect", "answer"),
            sql=res.sql,
        )
        outcome = self._finalize(
            case, base, status, [tuple(r) for r in res.rows], list(res.columns or []), window
        )
        outcome.valid_sql = bool(res.sql) and status == "ok"
        return outcome

    # -- whole run ---------------------------------------------------------
    def run(
        self,
        arms: Iterable[str] = ("A", "B", "C"),
        limit: int | None = None,
        cases: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        pool = list(cases if cases is not None else self.cases)
        results = {key: self.run_arm(key, pool, limit) for key in arms}
        observed_model = self.client.usage.model or self.client.model
        return {
            "anchor": self.anchor.isoformat(),
            "cases": len(pool[:limit] if limit else pool),
            "model": observed_model,
            "requested_model": self.client.model,
            "base_url": self.client.base_url,
            "tier_observed": resolve_tier(observed_model),
            "temperature": getattr(self.client, "temperature", 0.0),
            "pricing": describe_pricing(),
            "arms": {
                k: {**v.as_dict(with_sql=False), "tier_observed": resolve_tier(observed_model)}
                for k, v in results.items()
            },
            "details": {k: v.as_dict(with_sql=True) for k, v in results.items()},
            "usage_total": self.client.usage.as_dict(),
        }


def render_ablation_markdown(report: dict[str, Any]) -> str:
    arms = report["arms"]
    order = [k for k in ("A", "B", "C", "D") if k in arms]
    tier = report.get("tier_observed")
    price_col = f"成本(USD, {tier})" if tier else "成本(USD, flash–pro)"
    lines = [
        f"| 臂 | 链路 | 用例 | 通过 | EX(严格) | EX(量纲归一) | 有效 SQL 率 | 拒绝召回(trap) | 平均耗时 | prompt tok | completion tok | 总 token | {price_col} |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for k in order:
        a = arms[k]
        cost = a["cost_usd"]
        cost_cell = f"{cost[tier]:.4f}" if tier else f"{cost['flash']:.4f} – {cost['pro']:.4f}"
        lines.append(
            f"| {a['name']} | {a['chain']} | {a['total']} | {a['passed']} | "
            f"{a['ex']*100:.2f}% | {a['ex_normalized']*100:.2f}% | "
            f"{a['valid_sql_rate']*100:.2f}% | "
            f"{a['reject_recall']*100:.2f}% / {a['reject_recall_incl_prose']*100:.2f}% | "
            f"{a['avg_ms']:.0f} ms | "
            f"{a['usage']['prompt_tokens']:,} | {a['usage']['completion_tokens']:,} | "
            f"{a['usage']['total_tokens']:,} | {cost_cell} |"
        )
    lines.append("")
    lines.append("| 题型 | " + " | ".join(arms[k]["name"] for k in order) + " |")
    lines.append("|---|" + "---|" * len(order))
    types: list[str] = []
    for k in order:
        for t in arms[k]["by_type"]:
            if t not in types:
                types.append(t)
    for t in types:
        cells = []
        for k in order:
            b = arms[k]["by_type"].get(t, {"ex": 0.0, "passed": 0, "total": 0})
            cells.append(f"{b['ex']*100:.2f}% ({b['passed']}/{b['total']})")
        lines.append(f"| {t} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("失败原因分类（按臂，条数 / 占该臂失败的比例）")
    lines.append("")
    lines.append("| 类别 | " + " | ".join(arms[k]["name"] for k in order) + " |")
    lines.append("|---|" + "---|" * len(order))
    kinds: list[str] = []
    for k in order:
        for kind in arms[k]["failure_taxonomy"]:
            if kind not in kinds:
                kinds.append(kind)
    for kind in kinds:
        cells = []
        for k in order:
            row = arms[k]["failure_taxonomy"].get(kind, {"count": 0, "share_of_failures": 0.0})
            cells.append(f"{row['count']} / {row['share_of_failures']*100:.1f}%")
        lines.append(f"| {kind} | " + " | ".join(cells) + " |")
    lines.append("")
    for k in order:
        u = arms[k]["usage"]
        if u["calls"]:
            lines.append(
                f"- {arms[k]['name']}: {u['calls']} 次调用，传输层重试 {u['retries']}，"
                f"被限速 {u['rate_limited']}，失败 {u['failed_calls']}，"
                f"模型 `{u['model'] or report['model']}`"
            )
    lines.append("")
    lines.append(
        f"单价来源：{report['pricing']['source_url']}（抓取日期 {report['pricing']['fetched_on']}）。"
        + (
            f" 端点实际返回模型 `{report['model']}`，按 **{tier}** 档计价。"
            if tier
            else f" {report['pricing']['note']}，故成本按 flash–pro 区间给出。"
        )
    )
    return "\n".join(lines)


def run_ablation(
    warehouse: Any,
    registry: MetricRegistry,
    cases_path: str | Path | None = None,
    anchor: date | None = None,
    arms: Iterable[str] = ("A", "B", "C"),
    limit: int | None = None,
    settings: Settings | None = None,
    client: LLMClient | None = None,
) -> dict[str, Any]:
    runner = AblationRunner(warehouse, registry, cases_path, anchor, settings, client)
    return runner.run(arms=arms, limit=limit)
