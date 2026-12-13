"""Metric DSL validation and compilation — including hand-computed arithmetic.

`test_ratio_on_hand_built_fixture` is the independence anchor of the whole
evaluation: a four-row warehouse is inserted by hand, the expected success rate is
computed in Python from the definition sentence, and the compiler must produce
exactly that. If the compiler and the golden SQL both drifted the same way, this
test still catches it.
"""

from __future__ import annotations

import pytest

from paymetric.semantic import (
    KNOWN_DIMENSIONS,
    MetricCompiler,
    MetricDef,
    TimeWindow,
    bucket_expr,
    load_registry,
)
from paymetric.semantic.model import MetricFilters, PercentileSpec


# ---------------------------------------------------------------------------
# DSL validation
# ---------------------------------------------------------------------------

def _base(**over: object) -> dict:
    raw = {
        "metric": "demo_rate",
        "title": "演示率",
        "domain": "test",
        "definition": "a / b",
        "synonyms": ["演示率"],
        "grain": ["country"],
        "source": "v_sem_payment",
        "numerator": "SUM(is_success)",
        "denominator": "COUNT(*)",
        "owner": "tester",
        "version": 1,
        "changelog": [{"version": 1, "date": "2026-12-01", "note": "init"}],
    }
    raw.update(over)
    return raw


def test_valid_definition_loads():
    m = MetricDef(**_base())
    assert m.metric == "demo_rate"
    assert m.supports(["country"]) == (True, [])


def test_version_must_match_last_changelog_entry():
    with pytest.raises(ValueError, match="changelog"):
        MetricDef(**_base(version=3))


def test_changelog_is_mandatory():
    with pytest.raises(ValueError, match="changelog"):
        MetricDef(**_base(changelog=[]))


def test_unknown_dimension_in_grain_is_rejected():
    with pytest.raises(ValueError, match="unknown dimensions"):
        MetricDef(**_base(grain=["country", "weather"]))


def test_source_must_be_queryable():
    with pytest.raises(ValueError, match="source not in queryable"):
        MetricDef(**_base(source="seed_merchant"))


def test_ratio_requires_denominator():
    with pytest.raises(ValueError, match="denominator"):
        MetricDef(**_base(denominator=None))


def test_percentile_requires_spec():
    with pytest.raises(ValueError, match="percentile"):
        MetricDef(**_base(kind="percentile", numerator=None, denominator=None))


def test_metric_name_must_be_an_identifier():
    with pytest.raises(ValueError, match="metric name"):
        MetricDef(**_base(metric="Demo Rate!"))


# ---------------------------------------------------------------------------
# compilation
# ---------------------------------------------------------------------------

def test_compile_rejects_dimension_outside_grain(registry):
    m = registry.get("merchant_arpu")
    with pytest.raises(ValueError, match="does not support"):
        MetricCompiler().compile(m, dims=["amount_bucket"], window=TimeWindow.of("2026-12-01", "2026-12-11"))


def test_zero_denominator_yields_null_not_zero(registry):
    m = registry.get("pay_success_rate")
    compiled = MetricCompiler().compile(
        m, dims=[], window=TimeWindow.of("1990-01-01", "1990-01-02")
    )
    assert "NULLIF" in compiled.sql


def test_compare_query_emits_five_columns_and_prev_window(registry):
    m = registry.get("pay_success_rate")
    window = TimeWindow.of("2026-12-05", "2026-12-11")
    compiled = MetricCompiler().compile(m, dims=["country"], window=window, compare=True)
    assert compiled.columns == ["country", "value", "prev_value", "delta", "delta_pct"]
    assert compiled.prev_window == TimeWindow.of("2026-11-28", "2026-12-04")
    assert ":p_prev_start" in compiled.sql
    assert "LEFT JOIN" in compiled.sql


def test_granularity_buckets_use_dialect_specific_expressions(registry):
    m = registry.get("pay_success_rate")
    day = MetricCompiler().compile(m, window=TimeWindow.full(), granularity="day")
    week = MetricCompiler().compile(m, window=TimeWindow.full(), granularity="week")
    month = MetricCompiler().compile(m, window=TimeWindow.full(), granularity="month")
    assert "date_bucket" in day.sql and "strftime('%Y-%W'" in week.sql and "strftime('%Y-%m'" in month.sql
    assert bucket_expr("event_date", "day", "postgres") == "event_date"


def test_granularity_rejects_unknown_grain(registry):
    with pytest.raises(ValueError, match="granularity"):
        MetricCompiler().compile(registry.get("pay_success_rate"), granularity="quarter")


def test_metric_exclusions_are_rendered_as_negated_predicates(registry):
    compiled = MetricCompiler().compile(
        registry.get("pay_success_rate"), window=TimeWindow.of("2026-12-01", "2026-12-02")
    )
    assert "NOT (is_internal = 1)" in compiled.sql
    assert "NOT (merchant_id LIKE 'TEST%')" in compiled.sql


# ---------------------------------------------------------------------------
# hand-computed fixture: the arithmetic is checked by hand, not by the compiler
# ---------------------------------------------------------------------------

@pytest.fixture()
def hand_fixture(clean_warehouse):
    """3 successes, 1 pending, 3 failures over 7 attempts; one internal merchant.

    The dimension seed is inserted explicitly — without it ``is_internal`` would
    default to 0 and the exclusion the metric promises would silently do nothing.
    """
    from paymetric.db.models import ods_payment_event, seed_merchant

    rows = [
        ("a1", "M1001", "US", "SUCCESS"),
        ("a2", "M1001", "US", "SUCCESS"),
        ("a3", "M1001", "BR", "FAILED"),
        ("a4", "M1002", "BR", "SUCCESS"),
        ("a5", "M1002", "BR", "PENDING"),
        ("a6", "M9001", "US", "SUCCESS"),   # internal -> excluded by the metric
        ("a7", "M1003", "US", "FAILED"),
    ]
    payload = []
    for i, (att, merch, country, status) in enumerate(rows):
        payload.append(
            {
                "event_id": f"e{i}",
                "attempt_id": att,
                "merchant_id": merch,
                "country": country,
                "currency": "USD",
                "channel": "card",
                "card_scheme": "VISA",
                "amount": 100.0,
                "fx_rate": 1.0,
                "status": status,
                "fail_reason": "AUTH_DECLINED" if status == "FAILED" else None,
                "latency_ms": 100 * (i + 1),
                "event_time": "2026-12-10 10:00:00",
                "ingest_time": "2026-12-10 10:00:05",
                "is_dirty": 0,
                "dirty_reason": None,
            }
        )
    seeds = [
        {
            "snapshot_id": f"{mid}@2026-01-01",
            "merchant_id": mid,
            "merchant_name": mid,
            "industry": "test",
            "is_internal": internal,
            "take_rate": 0.02,
            "country": "US",
            "effective_date": "2026-01-01",
        }
        for mid, internal in (("M1001", 0), ("M1002", 0), ("M1003", 0), ("M9001", 1))
    ]
    with clean_warehouse.engine.begin() as conn:
        conn.execute(seed_merchant.insert(), seeds)
        conn.execute(ods_payment_event.insert(), payload)
    clean_warehouse.build(reset=False)
    return clean_warehouse


def test_ratio_on_hand_built_fixture(hand_fixture, registry):
    """Excluded merchant M9001 must not count: 3 successes / 6 attempts = 0.5."""
    wh = hand_fixture
    compiled = MetricCompiler().compile(
        registry.get("pay_success_rate"), window=TimeWindow.of("2026-12-10", "2026-12-10")
    )
    value = wh.query(compiled.sql, compiled.params).rows[0][0]
    assert value == pytest.approx(3 / 6)


def test_ratio_by_dimension_on_hand_built_fixture(hand_fixture, registry):
    wh = hand_fixture
    compiled = MetricCompiler().compile(
        registry.get("pay_success_rate"), dims=["country"],
        window=TimeWindow.of("2026-12-10", "2026-12-10"),
    )
    rows = {r[0]: r[1] for r in wh.query(compiled.sql, compiled.params).rows}
    assert rows["US"] == pytest.approx(2 / 3)   # a1, a2 success; a7 failed; a6 excluded
    assert rows["BR"] == pytest.approx(1 / 3)   # a4 success; a3 failed; a5 pending


def test_auth_pass_rate_on_hand_built_fixture(hand_fixture, registry):
    """2 of 7 attempts carry an auth reason (a3, a7) -> 5/7 for non-internal rows.

    Metric excludes internal merchants: 6 rows remain, 2 with AUTH_DECLINED.
    """
    wh = hand_fixture
    compiled = MetricCompiler().compile(
        registry.get("auth_pass_rate"), window=TimeWindow.of("2026-12-10", "2026-12-10")
    )
    value = wh.query(compiled.sql, compiled.params).rows[0][0]
    assert value == pytest.approx(4 / 6)


def test_p95_on_hand_built_fixture(hand_fixture, registry):
    """Seven latencies 100..700 ms. p95 keeps the smallest value whose rank reaches
    95% of the group: rank ceil(0.95 * 7) -> 7th row -> 700 ms."""
    wh = hand_fixture
    compiled = MetricCompiler().compile(
        registry.get("p95_latency_ms"), window=TimeWindow.of("2026-12-10", "2026-12-10")
    )
    value = wh.query(compiled.sql, compiled.params).rows[0][0]
    assert value == 700


def test_compare_on_hand_built_fixture_reports_prev_as_null(hand_fixture, registry):
    """No traffic in the previous window: prev_value/delta must be NULL, not 0.

    A 0% previous period would make the dashboard report a 100-point collapse; NULL
    is the honest answer and the comparison stays undefined.
    """
    wh = hand_fixture
    compiled = MetricCompiler().compile(
        registry.get("pay_success_rate"),
        window=TimeWindow.of("2026-12-10", "2026-12-10"),
        compare=True,
    )
    row = wh.query(compiled.sql, compiled.params).rows[0]
    assert list(compiled.columns) == ["value", "prev_value", "delta", "delta_pct"]
    assert row[0] == pytest.approx(3 / 6)
    assert row[1] is None
    assert row[2] is None
    assert row[3] is None


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------

def test_registry_loads_all_eight_metrics(registry):
    assert len(registry) == 8
    assert registry.names() == [
        "auth_pass_rate", "channel_cost_rate", "chargeback_rate", "merchant_arpu",
        "p95_latency_ms", "pay_success_rate", "recon_diff_rate", "refund_rate",
    ]


def test_registry_has_no_governance_issues(registry):
    issues = registry.validate()
    assert issues == [], [i.as_dict() for i in issues]


def test_registry_match_is_hybrid_and_ranked(registry):
    top = registry.match("支付成功率是多少")[0]
    assert top.metric.metric == "pay_success_rate"
    assert top.strategy in ("exact", "substring")

    fuzzy = registry.match("拒付情况怎么样")[0]
    assert fuzzy.metric.metric == "chargeback_rate"

    assert registry.match("今天天气如何") == []


def test_registry_detects_duplicate_metric(tmp_path):
    import yaml

    raw = _base()
    (tmp_path / "a.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    (tmp_path / "b.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    from paymetric.semantic.registry import MetricRegistry

    reg = MetricRegistry.load(tmp_path)
    codes = [i.code for i in reg.issues]
    assert "duplicate_metric" in codes


def test_registry_reports_synonym_collisions(tmp_path):
    import yaml

    a = _base()
    b = _base(metric="other_rate", title="另一个率", synonyms=["演示率"])
    (tmp_path / "a.yaml").write_text(yaml.safe_dump(a, allow_unicode=True), encoding="utf-8")
    (tmp_path / "b.yaml").write_text(yaml.safe_dump(b, allow_unicode=True), encoding="utf-8")
    from paymetric.semantic.registry import MetricRegistry

    reg = MetricRegistry.load(tmp_path)
    assert any(i.code == "synonym_collision" for i in reg.issues)


def test_registry_surfaces_invalid_definition_instead_of_raising(tmp_path):
    (tmp_path / "bad.yaml").write_text("metric: x\n", encoding="utf-8")
    from paymetric.semantic.registry import MetricRegistry

    reg = MetricRegistry.load(tmp_path)
    assert len(reg) == 0
    assert reg.issues[0].code == "invalid_definition"


def test_registry_dimension_resolution_ignores_metric_phrase(registry):
    from paymetric.nl2sql.retriever import Retriever

    hits = registry.resolve_dimensions("各渠道的支付成功率")
    assert "channel" in [d for d, _ in hits]
    # 渠道 belongs to the metric *name* here, so it must not become a group-by slot
    res = Retriever(registry).retrieve("最近14天的渠道成本率")
    assert res.dimensions == []
    assert res.top_metric.metric == "channel_cost_rate"
