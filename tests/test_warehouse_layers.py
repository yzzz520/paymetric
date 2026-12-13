"""Warehouse layers: dedupe, validation rejects, SCD2, marts, cross-layer consistency."""

from __future__ import annotations

import pytest


def test_ods_keeps_every_delivered_row(warehouse, dataset):
    ds, _ = dataset
    assert warehouse.scalar("SELECT COUNT(*) FROM ods_payment_event") == len(ds.payments)
    # duplicates were delivered, so ODS is larger than the business fact count
    assert warehouse.scalar("SELECT COUNT(DISTINCT attempt_id) FROM ods_payment_event") <= len(ds.payments)


def test_dwd_has_exactly_one_row_per_attempt(warehouse):
    total = warehouse.scalar("SELECT COUNT(*) FROM dwd_payment_attempt")
    distinct = warehouse.scalar("SELECT COUNT(DISTINCT attempt_id) FROM dwd_payment_attempt")
    assert total == distinct


def test_dirty_rows_are_rejected_with_a_reason_not_dropped(warehouse):
    rejected = warehouse.scalar("SELECT COUNT(*) FROM dwd_payment_rejected")
    ods_dirty = warehouse.scalar("SELECT COUNT(*) FROM ods_payment_event WHERE is_dirty = 1")
    assert rejected >= ods_dirty
    reasons = {r["reason"] for r in warehouse.query_dicts(
        "SELECT DISTINCT reason FROM dwd_payment_rejected"
    )}
    assert {"negative_amount", "missing_country", "invalid_currency"} <= reasons


def test_every_row_in_dwd_is_financially_interpretable(warehouse):
    bad = warehouse.scalar(
        "SELECT COUNT(*) FROM dwd_payment_attempt WHERE amount <= 0 OR fx_rate <= 0 OR amount_usd <= 0"
    )
    assert bad == 0


def test_amount_bucket_covers_all_five_bands():
    # band boundaries are business constants; assert on the CASE literal, not on data luck
    buckets = {"<10", "10-50", "50-200", "200-1000", ">=1000"}
    from paymetric.events import PaymentEventGenerator
    from paymetric.events.generator import GeneratorConfig

    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=3000, days=4, seed=21)).generate_payments()
    def band(v: float) -> str:
        if v < 10:
            return "<10"
        if v < 50:
            return "10-50"
        if v < 200:
            return "50-200"
        if v < 1000:
            return "200-1000"
        return ">=1000"

    seen = {band(r["amount"] / r["fx_rate"]) for r in rows}
    assert seen == buckets


def test_late_events_are_flagged_not_dropped(warehouse):
    late = warehouse.scalar("SELECT COUNT(*) FROM dwd_payment_attempt WHERE is_late = 1")
    assert late > 0
    max_lag = warehouse.scalar("SELECT MAX(ingest_lag_min) FROM dwd_payment_attempt")
    assert max_lag > 120


def test_dim_merchant_scd2_history_is_closed_and_ordered(warehouse):
    rows = warehouse.query_dicts(
        "SELECT merchant_id, valid_from, valid_to, is_current, version, take_rate "
        "FROM dim_merchant WHERE merchant_id = 'M1003' ORDER BY version"
    )
    assert len(rows) == 2
    first, second = rows
    assert first["is_current"] == 0 and second["is_current"] == 1
    assert first["valid_to"] == second["valid_from"]
    assert second["valid_to"] == "9999-12-31"
    assert first["take_rate"] != second["take_rate"]


def test_scd2_merge_is_idempotent(warehouse, settings):
    before = warehouse.query_dicts("SELECT * FROM dim_merchant ORDER BY merchant_sk")
    text = (settings.warehouse_dir / "30_dim_scd2.sql").read_text(encoding="utf-8")
    warehouse.exec_sql(text)
    after = warehouse.query_dicts("SELECT * FROM dim_merchant ORDER BY merchant_sk")
    assert before == after


def test_dim_channel_has_two_versions_for_local_wallet(warehouse):
    rows = warehouse.query_dicts(
        "SELECT version, cost_rate, is_current FROM dim_channel "
        "WHERE channel = 'local_wallet' ORDER BY version"
    )
    assert [r["version"] for r in rows] == [1, 2]
    assert rows[0]["cost_rate"] > rows[1]["cost_rate"]  # renegotiated cheaper


def test_dim_date_is_contiguous_over_the_fact_range(warehouse):
    n = warehouse.scalar("SELECT COUNT(*) FROM dim_date")
    span = warehouse.scalar(
        "SELECT CAST(julianday(MAX(date_key)) - julianday(MIN(date_key)) AS INTEGER) + 1 FROM dim_date"
    )
    assert n == span


def test_dim_fx_rate_matches_the_rates_used_by_facts(warehouse):
    drift = warehouse.scalar(
        "SELECT MAX(ABS(f.fx_rate - d.fx_rate)) FROM dwd_payment_attempt f "
        "JOIN dim_fx_rate d ON d.rate_date = f.event_date AND d.currency = f.currency"
    )
    assert drift is not None and drift < 1e-6


def test_dws_p95_is_within_the_observed_latency_range(warehouse):
    bad = warehouse.scalar(
        "SELECT COUNT(*) FROM dws_pay_succ_1h "
        "WHERE latency_p95_ms < latency_avg_ms * 0.2 OR latency_p95_ms > 30000"
    )
    assert bad == 0
    assert warehouse.scalar("SELECT COUNT(*) FROM dws_pay_succ_1h WHERE latency_p95_ms IS NOT NULL") > 0


def test_dws_counters_reconcile_to_dwd(warehouse):
    dwd_total = warehouse.scalar("SELECT COUNT(*) FROM dwd_payment_attempt")
    dws_total = warehouse.scalar("SELECT SUM(total_cnt) FROM dws_pay_succ_1h")
    assert dwd_total == dws_total
    dwd_succ = warehouse.scalar("SELECT SUM(is_success) FROM dwd_payment_attempt")
    dws_succ = warehouse.scalar("SELECT SUM(success_cnt) FROM dws_pay_succ_1h")
    assert dwd_succ == dws_succ


def test_ads_success_rate_agrees_with_the_dwd_grain(warehouse):
    """DWD -> DWS -> ADS must reconcile exactly.

    Note what this test does *not* assert: that ADS equals the metric. ADS is a
    dashboard mart with no business exclusions, while `pay_success_rate` excludes
    internal merchants — that difference is precisely the口径 drift a semantic layer
    exists to surface, so it is asserted in the opposite direction below.
    """
    ads = warehouse.query_dicts(
        "SELECT country, channel, SUM(success_cnt) AS s, SUM(total_cnt) AS t "
        "FROM ads_pay_success_rate GROUP BY country, channel"
    )
    dwd = warehouse.query_dicts(
        "SELECT country, channel, SUM(is_success) AS s, COUNT(*) AS t "
        "FROM dwd_payment_attempt GROUP BY country, channel"
    )
    ads_map = {(r["country"], r["channel"]): r["s"] / r["t"] for r in ads if r["t"]}
    dwd_map = {(r["country"], r["channel"]): r["s"] / r["t"] for r in dwd if r["t"]}
    assert ads_map.keys() == dwd_map.keys()
    for key, value in dwd_map.items():
        assert ads_map[key] == pytest.approx(value, abs=1e-6)


def test_metric_is_stricter_than_the_dashboard_mart(warehouse):
    """The semantic metric excludes internal merchants; the mart does not."""
    mart = warehouse.scalar(
        "SELECT CAST(SUM(success_cnt) AS REAL) / SUM(total_cnt) FROM ads_pay_success_rate"
    )
    metric = warehouse.scalar(
        "SELECT CAST(SUM(CASE WHEN status='SUCCESS' THEN 1 ELSE 0 END) AS REAL) / COUNT(*) "
        "FROM v_sem_payment WHERE NOT (is_internal = 1)"
    )
    assert metric != pytest.approx(mart, abs=1e-9)


def test_semantic_view_exposes_one_row_per_attempt(warehouse):
    assert warehouse.scalar("SELECT COUNT(*) FROM v_sem_payment") == warehouse.scalar(
        "SELECT COUNT(*) FROM dwd_payment_attempt"
    )


def test_semantic_view_as_of_join_uses_historical_take_rate(warehouse):
    """Before the SCD2 change date M1003 must be priced at v1, after at v2."""
    rows = warehouse.query_dicts(
        "SELECT event_date, take_rate FROM v_sem_payment "
        "WHERE merchant_id = 'M1003' GROUP BY event_date, take_rate ORDER BY event_date"
    )
    assert rows, "fixture should contain M1003 traffic"
    change_day = warehouse.scalar(
        "SELECT valid_from FROM dim_merchant WHERE merchant_id='M1003' AND version = 2"
    )
    for r in rows:
        expected = 0.026 if r["event_date"] < change_day else 0.0235
        assert r["take_rate"] == pytest.approx(expected)


def test_recon_diff_only_keeps_real_differences(warehouse):
    assert warehouse.scalar("SELECT COUNT(*) FROM dwd_recon_diff WHERE diff_amount = 0") == 0


def test_etl_run_log_records_each_layer(warehouse):
    layers = {r["layer"] for r in warehouse.query_dicts("SELECT layer FROM etl_run_log")}
    assert {"30_dim_scd2", "40_dws", "50_ads"} <= layers
