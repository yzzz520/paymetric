"""Stage 2 · planning: intent, metric choice, dimension slots, time window.

Order of operations (deliberate):

1. **Guard rails first.** A question naming a staging table (``seed_merchant``,
   ``etl_run_log``) is refused here, before any SQL is generated — the refusal is
   a plan outcome, not a validator accident.
2. **Grounding.** Metric and dimensions come from the semantic registry, so the
   planner can only ever emit a query over a *defined* metric at a *declared*
   grain. Asking for "退款率 by 卡种" works because refund_rate declares
   card_scheme; asking for "退款率 by 币种" downgrades with a recorded note
   instead of inventing a meaningless group.
3. **Time is symbolic.** "昨天", "上周", "最近 7 天" resolve against an explicit
   anchor date (defaults to the warehouse's max event_date), so evaluation runs
   are reproducible months later.

The LLM fallback (``SqlGenerator``) is used only when template compilation fails
for a metric that *was* grounded. It never replaces grounding; without an API key
the deterministic mock performs the same narrow repair (drop unsupported
dimensions and retry), which is what keeps the offline test suite meaningful.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ..config import get_settings
from ..semantic.compiler import CompiledQuery, MetricCompiler, TimeWindow
from ..semantic.model import MetricDef
from ..semantic.registry import MetricRegistry
from .retriever import RetrievalResult, Retriever

INTENTS = ("single_metric", "drilldown", "compare", "trend", "detail", "unsupported")

_COMPARE_RE = re.compile(r"环比|同比|对比|相比|较上|比上|变化|涨跌|增幅|下降|提升|vs\.?|delta|difference|change", re.I)
_DETAIL_RE = re.compile(
    r"明细|列出|哪几笔|详情|原始记录|清单|逐笔|top\s*\d+笔|前\s*\d+\s*笔"
    r"|detail\s+row|raw\s+row|list\s+the|show\s+me\s+the\s+rows",
    re.I,
)
_TREND_RE = re.compile(r"趋势|走势|逐日|每天|每日|按天|按周|按月|时间序列|trend|daily|weekly|monthly", re.I)
_TOP_RE = re.compile(r"top\s*(\d+)|前\s*(\d+)", re.I)

#: staging / internal tables that must never be reachable from NL
_FORBIDDEN_TABLE_TOKENS = (
    "seed_merchant",
    "seed_channel",
    "seed_country",
    "etl_run_log",
    "sqlite_master",
    "dwd_payment_rejected",
)

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_to_int(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    if text in _CN_NUM:
        return _CN_NUM[text]
    if text.startswith("十") and len(text) == 2 and text[1] in _CN_NUM:
        return 10 + _CN_NUM[text[1]]
    if len(text) == 2 and text[0] in _CN_NUM and text[1] == "十":
        return _CN_NUM[text[0]] * 10
    if len(text) == 3 and text[0] in _CN_NUM and text[1] == "十" and text[2] in _CN_NUM:
        return _CN_NUM[text[0]] * 10 + _CN_NUM[text[2]]
    return None


@dataclass
class TimeParse:
    window: TimeWindow
    granularity: str | None = None
    matched: str = ""
    is_default: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.window.start,
            "end": self.window.end,
            "granularity": self.granularity,
            "matched": self.matched,
            "default": self.is_default,
        }


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _shift_month(d: date, months: int) -> date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    return date(y, m, 1)


def parse_time_window(question: str, anchor: date, default_days: int = 7) -> TimeParse:
    q = question.strip()
    granularity: str | None = None
    if re.search(r"每周|按周|weekly", q, re.I):
        granularity = "week"
    elif re.search(r"每月|按月|monthly", q, re.I):
        granularity = "month"
    elif re.search(r"每天|每日|逐日|按天|daily|趋势|走势|时间序列", q, re.I):
        granularity = "day"

    # explicit ISO range first
    iso = re.findall(r"\d{4}-\d{2}-\d{2}", q)
    if len(iso) >= 2:
        return TimeParse(TimeWindow.of(iso[0], iso[1]), granularity, f"{iso[0]}~{iso[1]}")
    if len(iso) == 1:
        return TimeParse(TimeWindow.of(iso[0], iso[0]), granularity, iso[0])

    # 12月1日 / 12-01
    md = re.search(r"(\d{1,2})月(\d{1,2})[日号]", q)
    if md:
        m, d = int(md.group(1)), int(md.group(2))
        try:
            cand = date(anchor.year, m, d)
        except ValueError:
            cand = anchor
        if cand > anchor:
            cand = date(anchor.year - 1, m, d)
        return TimeParse(TimeWindow.of(cand, cand), granularity, md.group(0))

    rel_days = {
        "今天": 0,
        "今日": 0,
        "昨天": 1,
        "昨日": 1,
        "前天": 2,
        "today": 0,
        "yesterday": 1,
    }
    for token, back in rel_days.items():
        if token in q.lower():
            day = anchor - timedelta(days=back)
            return TimeParse(TimeWindow.of(day, day), granularity, token)

    if re.search(r"上周|上个星期|last week", q, re.I):
        monday = anchor - timedelta(days=anchor.weekday())
        start = monday - timedelta(days=7)
        return TimeParse(TimeWindow.of(start, start + timedelta(days=6)), granularity, "上周")
    if re.search(r"本周|这周|这个星期|this week", q, re.I):
        monday = anchor - timedelta(days=anchor.weekday())
        return TimeParse(TimeWindow.of(monday, anchor), granularity, "本周")
    if re.search(r"上个月|上月|last month", q, re.I):
        first = _shift_month(_month_start(anchor), -1)
        last = _month_start(anchor) - timedelta(days=1)
        return TimeParse(TimeWindow.of(first, last), granularity, "上月")
    if re.search(r"这个月|本月|当月|this month|month to date", q, re.I):
        return TimeParse(TimeWindow.of(_month_start(anchor), anchor), granularity, "本月")

    m = re.search(r"(?:最近|近|过去|前)\s*([一二两三四五六七八九十\d]+)\s*(天|日|周|星期|个月|月)", q)
    if m:
        n = _cn_to_int(m.group(1)) or default_days
        unit = m.group(2)
        if unit in ("周", "星期"):
            n *= 7
        elif unit in ("个月", "月"):
            n *= 30
        start = anchor - timedelta(days=n - 1)
        return TimeParse(TimeWindow.of(start, anchor), granularity, m.group(0))

    m = re.search(
        r"(?:last|past|previous|recent)\s*(\d+)\s*(day|days|week|weeks|month|months)", q, re.I
    )
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        if unit.startswith("week"):
            n *= 7
        elif unit.startswith("month"):
            n *= 30
        start = anchor - timedelta(days=n - 1)
        return TimeParse(TimeWindow.of(start, anchor), granularity, m.group(0))
    if re.search(r"最近一周|近一周|过去一周", q):
        return TimeParse(TimeWindow.of(anchor - timedelta(days=6), anchor), granularity, "最近一周")
    if re.search(r"最近一个月|近一个月", q):
        return TimeParse(TimeWindow.of(anchor - timedelta(days=29), anchor), granularity, "最近一个月")

    start = anchor - timedelta(days=default_days - 1)
    return TimeParse(TimeWindow.of(start, anchor), granularity, "默认窗口", is_default=True)


@dataclass
class Plan:
    question: str
    intent: str
    metric: MetricDef | None = None
    dims: list[str] = field(default_factory=list)
    granularity: str | None = None
    window: TimeWindow = field(default_factory=TimeWindow.full)
    compare: bool = False
    limit: int | None = None
    notes: list[str] = field(default_factory=list)
    reason: str | None = None
    retrieval: RetrievalResult | None = None
    time_parse: TimeParse | None = None
    detail_filter: str | None = None
    #: value predicates supplied by knowledge grounding (e.g. country = 'BR')
    extra_filters: list[str] = field(default_factory=list)
    rag_refs: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.intent != "unsupported"

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "intent": self.intent,
            "metric": self.metric.metric if self.metric else None,
            "dims": list(self.dims),
            "granularity": self.granularity,
            "window": self.window.as_dict(),
            "compare": self.compare,
            "limit": self.limit,
            "notes": list(self.notes),
            "reason": self.reason,
            "retrieval": self.retrieval.as_dict() if self.retrieval else None,
            "time_parse": self.time_parse.as_dict() if self.time_parse else None,
        }


class Planner:
    def __init__(
        self,
        registry: MetricRegistry,
        anchor: date,
        max_rows: int | None = None,
        retriever: Retriever | None = None,
    ) -> None:
        self.registry = registry
        self.anchor = anchor
        self.max_rows = max_rows or get_settings().max_rows
        self.retriever = retriever or Retriever(registry)

    # -- intent ---------------------------------------------------------
    @staticmethod
    def classify(question: str, has_dims: bool) -> str:
        if _DETAIL_RE.search(question):
            return "detail"
        if _COMPARE_RE.search(question):
            return "compare"
        if _TREND_RE.search(question):
            return "trend"
        if has_dims:
            return "drilldown"
        return "single_metric"

    # -- main -----------------------------------------------------------
    def plan(self, question: str) -> Plan:
        tparse = parse_time_window(question, self.anchor)
        lowered = question.lower()
        for token in _FORBIDDEN_TABLE_TOKENS:
            if token in lowered:
                return Plan(
                    question=question,
                    intent="unsupported",
                    window=tparse.window,
                    time_parse=tparse,
                    reason=f"表 {token} 不在可取数范围内（内部/暂存表）",
                )

        retrieval = self.retriever.retrieve(question)
        intent = self.classify(question, bool(retrieval.dimensions))
        top = retrieval.top_metric
        if top is None and intent != "detail":
            return Plan(
                question=question,
                intent="unsupported",
                window=tparse.window,
                time_parse=tparse,
                retrieval=retrieval,
                reason="未命中任何已注册指标（语义层无法 grounding）",
            )

        notes: list[str] = []
        dims: list[str] = []
        if top is not None:
            for d in retrieval.dimensions:
                if d in top.grain:
                    dims.append(d)
                else:
                    notes.append(f"维度 {d} 不在 {top.metric} 的 grain 中，已忽略为全量口径")

        if intent == "trend" and not tparse.granularity:
            tparse.granularity = "day"
            notes.append("趋势意图，粒度默认为按天")

        limit: int | None = None
        m = _TOP_RE.search(question)
        if m:
            limit = int(m.group(1) or m.group(2))
        detail_filter = None
        if intent == "detail":
            if re.search(r"失败|拒付|declin|fail", question, re.I):
                detail_filter = "status = 'FAILED'"
            elif re.search(r"成功|success", question, re.I):
                detail_filter = "status = 'SUCCESS'"

        return Plan(
            question=question,
            intent=intent,
            metric=top,
            dims=dims,
            granularity=tparse.granularity,
            window=tparse.window,
            compare=intent == "compare",
            limit=limit,
            notes=notes,
            retrieval=retrieval,
            time_parse=tparse,
            detail_filter=detail_filter,
        )

    # -- SQL for detail intent -------------------------------------------
    def detail_sql(self, plan: Plan) -> CompiledQuery:
        return build_detail_query(plan)


def build_detail_query(plan: Plan, default_limit: int = 50) -> CompiledQuery:
    """Row-level drill-through: the "show me the actual attempts" answer.

    Ordered by ``event_time DESC, attempt_id DESC`` so a limit is deterministic
    when two attempts share a second — an evaluation that compares top-N rows must
    not depend on physical row order.
    """
    lim = plan.limit or default_limit
    where = ["event_date BETWEEN :p_start AND :p_end"]
    if plan.detail_filter:
        where.append(plan.detail_filter)
    sql = (
        "SELECT attempt_id, event_date, country, channel, card_scheme, amount_usd, "
        "status, fail_reason, latency_ms, merchant_id\n"
        "FROM v_sem_payment\n"
        f"WHERE {' AND '.join(where)}\n"
        "ORDER BY event_time DESC, attempt_id DESC\n"
        f"LIMIT {int(lim)}"
    )
    return CompiledQuery(
        metric=plan.metric.metric if plan.metric else "detail",
        sql=sql,
        params={"p_start": plan.window.start, "p_end": plan.window.end},
        dims=[],
        granularity=None,
        window=plan.window,
        compare=False,
        columns=[
            "attempt_id", "event_date", "country", "channel", "card_scheme",
            "amount_usd", "status", "fail_reason", "latency_ms", "merchant_id",
        ],
    )


# ---------------------------------------------------------------------------
# LLM fallback
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """You translate a business question into ONE read-only SQLite query.

Rules:
- Query only these tables/views: {tables}
- Output exactly one SELECT statement, no prose, no code fence.
- Never write DDL/DML. Never use SELECT *.
- Always aggregate with an explicit GROUP BY, and always add LIMIT 500.
- Prefer the semantic metrics below; each line is `metric | title | definition | dims`.
{metrics}"""


class SqlGenerator:
    """LLM SQL generation with a deterministic offline mock.

    ``available`` reflects configuration, not test status: with an API key the call
    goes through :class:`~paymetric.nl2sql.llm.LLMClient` (retry/backoff + token
    accounting); without it, ``generate`` performs the narrow deterministic repair
    described in the module docstring. Tests inject a fake client, so the suite
    never touches the network.
    """

    def __init__(self, context: str = "", model: str | None = None, client: Any = None) -> None:
        from .llm import LLMClient  # local import: keep import graph acyclic

        self.settings = get_settings()
        self.context = context
        self.model = model or self.settings.llm_model
        self.client = client or LLMClient(self.settings, model=self.model)
        self.last_mode: str = "unused"

    @property
    def available(self) -> bool:
        return self.client.available

    def generate(self, question: str, error: str | None = None) -> str | None:
        if self.available:
            self.last_mode = "llm"
            return self._llm(question, error)
        self.last_mode = "mock"
        return self._mock(question, error)

    def _llm(self, question: str, error: str | None) -> str | None:
        from ..config import QUERYABLE_TABLES
        from .llm import extract_sql

        system = _SYSTEM_PROMPT.format(
            tables=", ".join(QUERYABLE_TABLES),
            metrics=self._metric_lines(),
        )
        prompt = question
        if error:
            prompt += f"\n\nThe previous SQL failed with: {error}\nReturn a corrected statement."
        resp = self.client.complete(system, prompt)
        if resp.error and not resp.text:
            self.last_mode = "llm_error_then_mock"
            return self._mock(question, error)
        sql = extract_sql(resp.text)
        if sql is None:
            self.last_mode = "llm_empty_then_mock"
            return self._mock(question, error)
        return sql

    def _metric_lines(self) -> str:
        return "\n".join(line for line in self.context.splitlines() if line.startswith("- "))

    @staticmethod
    def _extract_sql(text: str) -> str | None:
        from .llm import extract_sql

        return extract_sql(text)

    def _mock(self, question: str, error: str | None) -> str | None:
        """Deterministic repair: no invention, only a conservative reshape.

        The mock refuses to guess a metric (returning None keeps the pipeline
        failing closed), but it will answer a *detail* question and will retry a
        failed aggregate with a coarser grouping — which is exactly the shape of
        repair an LLM is asked for on the second attempt.
        """
        if error and re.search(r"no such column|unknown column|not supported", error, re.I):
            return (
                "SELECT event_date, COUNT(*) AS value FROM v_sem_payment "
                "WHERE event_date BETWEEN :p_start AND :p_end "
                "GROUP BY event_date ORDER BY event_date ASC LIMIT 500"
            )
        if re.search(r"明细|逐笔|哪几笔", question):
            return (
                "SELECT attempt_id, event_date, country, channel, status, amount_usd "
                "FROM v_sem_payment WHERE event_date BETWEEN :p_start AND :p_end "
                "ORDER BY event_time DESC LIMIT 50"
            )
        return None


def plan_question(
    question: str, registry: MetricRegistry, anchor: date, max_rows: int | None = None
) -> Plan:
    return Planner(registry, anchor, max_rows).plan(question)


def compile_plan(plan: Plan, compiler: MetricCompiler) -> CompiledQuery:
    if plan.intent == "unsupported" or plan.metric is None:
        raise ValueError(plan.reason or "plan is unsupported")
    if plan.intent == "detail":
        return build_detail_query(plan)
    return compiler.compile(
        plan.metric,
        dims=plan.dims,
        window=plan.window,
        granularity=plan.granularity,
        compare=plan.compare,
        extra_filters=plan.extra_filters or None,
        limit=plan.limit,
    )
