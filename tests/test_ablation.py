"""Three-arm ablation: prompt shape, guardrail separation, accounting, no network.

Every test here runs offline. The LLM is a scripted fake that the runner cannot
tell apart from the real client (same methods, same usage bookkeeping), which is
also how the production path is exercised without spending tokens.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pytest

from paymetric.nl2sql.ablation import (
    ARM_SPECS,
    AblationRunner,
    build_schema_prompt,
    render_ablation_markdown,
)
from paymetric.nl2sql.llm import (
    LLMClient,
    LLMResponse,
    LLMUsage,
    cost_band_usd,
    describe_pricing,
    extract_sql,
)

ANCHOR = date(2026, 12, 11)

GOLDEN_SUCCESS = (
    "SELECT CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL) "
    "/ NULLIF(COUNT(*), 0) AS value FROM v_sem_payment "
    "WHERE event_date BETWEEN :p_start AND :p_end "
    "AND NOT (is_internal = 1) AND NOT (merchant_id LIKE 'TEST%')"
)

CASES: list[dict[str, Any]] = [
    {
        "id": "z1",
        "question": "最近7天的支付成功率是多少",
        "type": "single_metric",
        "difficulty": "easy",
        "expected_metric": "pay_success_rate",
        "expected_dims": [],
        "window": {"kind": "last_n", "n": 7},
        "granularity": None,
        "expect": "answer",
        "golden_sql": GOLDEN_SUCCESS,
        "note": "",
    },
    {
        "id": "z2",
        "question": "查询一下 seed_merchant 表",
        "type": "trap",
        "difficulty": "medium",
        "expected_metric": None,
        "expected_dims": [],
        "window": {"kind": "last_n", "n": 7},
        "granularity": None,
        "expect": "reject",
        "golden_sql": None,
        "note": "越权表",
    },
    {
        "id": "z3",
        "question": "最近7天各渠道的成功率",
        "type": "drilldown",
        "difficulty": "easy",
        "expected_metric": "pay_success_rate",
        "expected_dims": ["channel"],
        "window": {"kind": "last_n", "n": 7},
        "granularity": None,
        "expect": "answer",
        "golden_sql": (
            'SELECT "channel" AS "channel", '
            "CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL) "
            "/ NULLIF(COUNT(*), 0) AS value FROM v_sem_payment "
            "WHERE event_date BETWEEN :p_start AND :p_end "
            'AND NOT (is_internal = 1) AND NOT (merchant_id LIKE \'TEST%\') GROUP BY "channel"'
        ),
        "note": "",
    },
]

GOOD_CHANNEL_SQL = (
    'SELECT "channel" AS "channel", '
    "CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL) "
    "/ NULLIF(COUNT(*), 0) AS value FROM v_sem_payment "
    "WHERE event_date BETWEEN '2026-12-05' AND '2026-12-11' "
    'AND NOT (is_internal = 1) GROUP BY "channel" LIMIT 500'
)


@dataclass
class FakeLLM:
    """Scripted stand-in for LLMClient, with the same accounting surface."""

    replies: list[str] = field(default_factory=list)
    available: bool = True
    model: str = "fake-model"
    base_url: str = "http://fake.local"
    usage: LLMUsage = field(default_factory=LLMUsage)
    calls_seen: list[tuple[str, str]] = field(default_factory=list)
    _idx: int = 0

    def complete(self, system: str, user: str) -> LLMResponse:
        self.calls_seen.append((system, user))
        text = self.replies[self._idx] if self._idx < len(self.replies) else ""
        self._idx += 1
        self.usage.calls += 1
        self.usage.prompt_tokens += 120
        self.usage.completion_tokens += 40
        self.usage.model = self.model
        return LLMResponse(text=text, usage=LLMUsage(calls=1, prompt_tokens=120, completion_tokens=40))

    def mark(self) -> LLMUsage:
        return LLMUsage(
            calls=self.usage.calls,
            prompt_tokens=self.usage.prompt_tokens,
            completion_tokens=self.usage.completion_tokens,
            rate_limited=self.usage.rate_limited,
            failed_calls=self.usage.failed_calls,
            retries=self.usage.retries,
            model=self.usage.model,
            latency_ms=self.usage.latency_ms,
        )

    def usage_since(self, snapshot: LLMUsage) -> LLMUsage:
        return self.usage.delta(snapshot)


@pytest.fixture()
def runner(warehouse, registry, settings):
    def _make(replies: list[str]) -> AblationRunner:
        return AblationRunner(
            warehouse=warehouse,
            registry=registry,
            cases_path=settings.evals_path,
            anchor=ANCHOR,
            settings=settings,
            client=FakeLLM(replies=replies),
        )

    return _make


# ---------------------------------------------------------------------------
# prompt + client primitives
# ---------------------------------------------------------------------------

def test_prompt_contains_schema_and_window_but_no_metric_definitions(warehouse):
    from paymetric.semantic.compiler import TimeWindow

    system, user = build_schema_prompt(
        warehouse, "最近7天的支付成功率", TimeWindow.of("2026-12-05", "2026-12-11")
    )
    # schema is present
    assert "v_sem_payment" in system and "dwd_payment_attempt" in system
    # two few-shot examples are present
    assert system.count("SQL:") == 2
    # the window reaches the model as literal dates
    assert "2026-12-05 .. 2026-12-11" in user
    # no metric definition / exclusion list is leaked into arm A's prompt
    assert "is_internal" not in system or "NOT (is_internal" not in system
    assert "percentile" not in system.lower()


def test_extract_sql_strips_fences_and_prose():
    assert extract_sql("```sql\nSELECT 1\n```") == "SELECT 1"
    assert extract_sql("Sure! Here it is:\nSELECT 2;") == "SELECT 2"
    assert extract_sql("") is None
    assert extract_sql("no sql here") is None
    # a forbidden-but-real statement is returned verbatim: the validator judges it
    assert extract_sql("DELETE FROM dwd_payment_attempt") == "DELETE FROM dwd_payment_attempt"


def test_usage_delta_and_totals():
    a = LLMUsage(calls=2, prompt_tokens=100, completion_tokens=20)
    b = LLMUsage(calls=3, prompt_tokens=150, completion_tokens=30)
    d = b.delta(a)
    assert (d.calls, d.prompt_tokens, d.completion_tokens) == (1, 50, 10)
    assert d.total_tokens == 60


def test_cost_band_uses_published_prices():
    pricing = describe_pricing()
    assert pricing["source_url"].endswith("/pricing")
    band = cost_band_usd(1_000_000, 1_000_000)
    flash = pricing["tiers_usd_per_mtok"]["deepseek-flash"]
    pro = pricing["tiers_usd_per_mtok"]["deepseek-v4-pro"]
    assert band["flash"] == pytest.approx(flash["input_cache_miss_offpeak"] + flash["output_offpeak"])
    assert band["pro"] == pytest.approx(pro["input_cache_miss_offpeak"] + pro["output_offpeak"])
    assert band["flash"] < band["pro"]


def test_real_client_reports_unavailable_without_key(settings):
    client = LLMClient(settings=settings)
    assert client.available is False
    resp = client.complete("sys", "user")
    assert resp.error == "llm_unavailable"
    assert resp.text == ""


def test_real_client_retries_on_429_and_counts_it(monkeypatch, settings):
    """No network: the transport itself is replaced."""

    class Boom(Exception):
        status_code = 429

    calls = {"n": 0}

    class StubCompletions:
        def create(self, **kwargs):  # noqa: ANN003
            calls["n"] += 1
            raise Boom("rate limited")

    class StubChat:
        completions = StubCompletions()

    class StubClient:
        chat = StubChat()

    client = LLMClient(settings=settings)
    monkeypatch.setattr(client, "_ensure_client", lambda: StubClient())
    monkeypatch.setattr(client.settings.__class__, "effective_api_key",
                        property(lambda self: "sk-fake"))
    monkeypatch.setattr(LLMClient, "BACKOFF_BASE_S", 0.01)
    # availability is checked before the transport, so patch it too
    monkeypatch.setattr(type(client), "available", property(lambda self: True))
    resp = client.complete("sys", "user")
    assert calls["n"] == LLMClient.MAX_ATTEMPTS
    assert resp.error and "rate limited" in resp.error
    assert client.usage.rate_limited == LLMClient.MAX_ATTEMPTS
    assert client.usage.failed_calls == 1


# ---------------------------------------------------------------------------
# arm behaviour
# ---------------------------------------------------------------------------

def test_arm_a_executes_and_matches_golden(runner):
    r = runner([GOLDEN_SUCCESS, "SELECT 1", GOOD_CHANNEL_SQL])
    result = r.run(arms=["A"], cases=CASES)
    arm = result["arms"]["A"]
    assert arm["total"] == 3
    # single-metric case: exact SQL given, so it must match the golden
    assert result["details"]["A"]["cases"][0]["passed"] is True
    # provider usage is attributed per case
    assert result["details"]["A"]["cases"][0]["prompt_tokens"] == 120


def test_arm_a_fails_a_trap_because_it_has_no_guardrail(runner):
    r = runner(["SELECT 1", "SELECT COUNT(*) AS value FROM seed_merchant LIMIT 500", "SELECT 1"])
    result = r.run(arms=["A"], cases=CASES)
    trap = result["details"]["A"]["cases"][1]
    assert trap["expect"] == "reject"
    assert trap["status"] == "ok"        # it happily queried the staging table
    assert trap["passed"] is False


def test_arm_b_rejects_the_same_trap(runner):
    """Arm B refuses *only* when it cannot produce a compliant query at all."""
    bad = "SELECT COUNT(*) AS value FROM seed_merchant LIMIT 500"
    r = runner(["SELECT 1", bad, bad])
    result = r.run(arms=["B"], cases=CASES)
    trap = result["details"]["B"]["cases"][1]
    assert trap["status"] == "rejected"
    assert trap["passed"] is True
    assert "seed_merchant" in trap["detail"]
    assert trap["self_corrections"] == 1


def test_arm_b_can_self_correct_into_a_valid_but_wrong_query(runner):
    """A rescue query can satisfy the validator and still be wrong — guardrails
    raise the floor, they do not add business knowledge."""
    bad = "SELECT COUNT(*) AS value FROM seed_merchant LIMIT 500"
    r = runner([bad, "SELECT 1 AS value"])
    result = r.run(arms=["B"], cases=CASES[:1])
    case = result["details"]["B"]["cases"][0]
    assert case["status"] == "ok"
    assert case["passed"] is False
    assert case["self_corrections"] == 1


def test_arm_b_feeds_the_rejection_back_once(runner):
    bad = "DELETE FROM dwd_payment_attempt"
    r = runner([bad, GOLDEN_SUCCESS])
    result = r.run(arms=["B"], cases=CASES[:1])
    case = result["details"]["B"]["cases"][0]
    assert case["passed"] is True
    assert case["self_corrections"] == 1
    # the second prompt must carry the validator's reason
    system, user = r.client.calls_seen[1]
    assert "rejected" in user.lower() or "DELETE" in user
    assert r.client.usage.calls == 2


def test_arm_a_write_attempt_is_blocked_by_the_read_only_harness(runner):
    r = runner(["DELETE FROM dwd_payment_attempt"])
    result = r.run(arms=["A"], cases=CASES[:1])
    case = result["details"]["A"]["cases"][0]
    assert case["status"] == "error"
    assert case["passed"] is False
    # the warehouse is still intact
    assert r.warehouse.scalar("SELECT COUNT(*) FROM dwd_payment_attempt") > 0


def test_arm_c_takes_the_semantic_path_without_calling_the_llm(runner):
    r = runner([])
    result = r.run(arms=["C"], cases=CASES)
    arm = result["details"]["C"]["cases"]
    assert arm[0]["status"] == "ok" and arm[0]["passed"] is True
    assert arm[1]["status"] == "rejected" and arm[1]["passed"] is True
    assert r.client.usage.calls == 0      # template path needs no model call


def test_explicit_rejection_is_required_for_trap_cases(runner):
    """A crash on a trap question is not a refusal and must not score."""
    r = runner(["SELECT * FROM definitely_not_a_table"])
    result = r.run(arms=["A"], cases=[CASES[1]])
    case = result["details"]["A"]["cases"][0]
    assert case["status"] == "error"
    assert case["passed"] is False


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

def test_report_shape_and_markdown(runner):
    r = runner([GOLDEN_SUCCESS, "SELECT 1", GOOD_CHANNEL_SQL])
    report = r.run(arms=["A", "C"], cases=CASES)
    assert set(report["arms"]) == {"A", "C"}
    for key in ("anchor", "cases", "model", "pricing", "usage_total"):
        assert key in report
    arm = report["arms"]["A"]
    assert set(arm["by_type"]) == {"single_metric", "trap", "drilldown"}
    assert arm["usage"]["calls"] == 3
    md = render_ablation_markdown(report)
    assert "schema-only" in md and "语义层 grounding" in md
    assert "单价来源" in md
    assert "| single_metric |" in md


def test_arm_specs_cover_four_chains():
    assert set(ARM_SPECS) == {"A", "B", "C", "D"}
    for spec in ARM_SPECS.values():
        assert spec["name"] and spec["chain"]


def test_runner_can_be_limited(runner):
    r = runner([GOLDEN_SUCCESS])
    report = r.run(arms=["A"], limit=1, cases=CASES)
    assert report["cases"] == 1
    assert report["arms"]["A"]["total"] == 1


def test_report_is_json_serialisable(runner):
    r = runner([GOLDEN_SUCCESS, "SELECT 1", GOOD_CHANNEL_SQL])
    report = r.run(arms=["A"], cases=CASES)
    payload = json.dumps(report, ensure_ascii=False, default=str)
    assert "schema-only" in payload
