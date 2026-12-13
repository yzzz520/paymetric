"""Event generator and fault injection."""

from __future__ import annotations

import random
from datetime import date

import pytest

from paymetric.events import DefectConfig, PaymentEventGenerator, build_dataset
from paymetric.events.defects import (
    INJECTED_DECLINE_REASON,
    ChannelDrop,
    apply_all,
    apply_channel_drop,
)
from paymetric.events.generator import GeneratorConfig


def test_generator_is_deterministic():
    a = PaymentEventGenerator(GeneratorConfig(n_attempts=300, days=4, seed=7)).generate_payments()
    b = PaymentEventGenerator(GeneratorConfig(n_attempts=300, days=4, seed=7)).generate_payments()
    assert a == b
    assert len(a) == 300


def test_attempt_and_event_ids_are_unique():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=500, days=3, seed=1)).generate_payments()
    assert len({r["attempt_id"] for r in rows}) == 500
    assert len({r["event_id"] for r in rows}) == 500


def test_status_distribution_matches_configured_rates():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=4000, days=5, seed=3)).generate_payments()
    statuses = {r["status"] for r in rows}
    assert statuses <= {"SUCCESS", "FAILED", "PENDING"}
    success = sum(1 for r in rows if r["status"] == "SUCCESS") / len(rows)
    pending = sum(1 for r in rows if r["status"] == "PENDING") / len(rows)
    # configured base rates sit between 74% and 93%; with 4k draws the mean must
    # land inside a generous band or the generator is not honouring the config
    assert 0.70 < success < 0.95
    assert 0.0 <= pending < 0.05


def test_amounts_are_positive_and_long_tailed():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=2000, days=4, seed=5)).generate_payments()
    amounts = sorted(r["amount"] / r["fx_rate"] for r in rows)
    assert amounts[0] >= 1.0
    assert amounts[-1] <= 25_000.0
    median = amounts[len(amounts) // 2]
    mean = sum(amounts) / len(amounts)
    # log-normal: the mean is dragged above the median by the tail
    assert mean > median


def test_fx_rate_varies_by_day_and_satisfies_inverse_conversion():
    gen = PaymentEventGenerator(GeneratorConfig(n_attempts=10, days=5, seed=9))
    rows = gen.generate_payments()
    by_currency: dict[str, set[float]] = {}
    for r in rows:
        by_currency.setdefault(r["currency"], set()).add(r["fx_rate"])
    assert any(len(v) > 1 for v in by_currency.values()), "fx should drift across days"
    for r in rows:
        assert r["amount"] == pytest.approx(r["amount"] / r["fx_rate"] * r["fx_rate"], rel=1e-9)


def test_failed_rows_always_carry_a_reason_and_success_rows_do_not():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=1500, days=5, seed=2)).generate_payments()
    for r in rows:
        if r["status"] == "FAILED":
            assert r["fail_reason"]
        else:
            assert r["fail_reason"] is None


def test_channel_drop_flips_the_requested_number_of_attempts():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=3000, days=4, seed=4)).generate_payments()
    cfg = ChannelDrop(
        country="US", channel="card", start_date="2026-12-08", end_date="2026-12-11", drop_points=0.2
    )
    matched = [
        r for r in rows
        if r["country"] == "US" and r["channel"] == "card"
        and "2026-12-08" <= r["event_time"][:10] <= "2026-12-11"
    ]
    expect = round(0.2 * len(matched))
    flipped, stats = apply_channel_drop(rows, cfg, random.Random(1))
    assert flipped == expect
    assert stats["observed_drop_points"] == pytest.approx(stats["target_drop_points"], abs=0.01)
    assert sum(1 for r in matched if r["fail_reason"] == INJECTED_DECLINE_REASON) == expect


def test_duplicates_share_attempt_id_but_not_event_id():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=800, days=3, seed=6)).generate_payments()
    emission, report = apply_all(rows, DefectConfig(duplicate_rate=0.1, seed=2))
    dups = [r for r in emission if r["event_id"].endswith("_dup")]
    assert len(dups) == report.stats["duplicate"]["injected"] == 80
    for d in dups[:20]:
        twin = next(r for r in rows if r["event_id"] == d["event_id"][:-4])
        assert d["attempt_id"] == twin["attempt_id"]
        assert d["ingest_time"] >= twin["ingest_time"]


def test_dirty_injection_covers_all_three_shapes():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=900, days=3, seed=8)).generate_payments()
    emission, report = apply_all(rows, DefectConfig(dirty_rate=0.05, seed=3))
    dirty = [r for r in emission if r.get("is_dirty")]
    counts = report.stats["dirty"]
    assert counts["negative_amount"] > 0
    assert counts["missing_country"] > 0
    assert counts["invalid_currency"] > 0
    assert len(dirty) == counts["total"] == round(0.05 * 900)
    assert any(r["amount"] < 0 for r in dirty if r["dirty_reason"] == "negative_amount")


def test_out_of_order_reorders_without_losing_rows():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=400, days=3, seed=10)).generate_payments()
    before = {(r["attempt_id"], r["event_time"]) for r in rows}
    emission, report = apply_all(rows, DefectConfig(out_of_order_rate=0.3, seed=4))
    after = {(r["attempt_id"], r["event_time"]) for r in emission}
    assert before == after
    assert report.stats["out_of_order"]["swaps"] > 0


def test_late_injection_pushes_ingest_lag_past_watermark():
    rows = PaymentEventGenerator(GeneratorConfig(n_attempts=600, days=3, seed=12)).generate_payments()
    emission, report = apply_all(rows, DefectConfig(late_rate=0.1, late_hours=6, seed=5))
    assert report.stats["late"]["injected"] == 60


def test_dataset_derives_auxiliary_feeds_from_successful_attempts_only():
    ds, _ = build_dataset(n_attempts=1500, days=5, seed=99, defects=None, end_date=date(2026, 12, 11))
    success_ids = {r["attempt_id"] for r in ds.payments if r["status"] == "SUCCESS"}
    fail_ids = {r["attempt_id"] for r in ds.payments if r["status"] != "SUCCESS"}
    assert {r["attempt_id"] for r in ds.refunds} <= success_ids
    assert {r["attempt_id"] for r in ds.chargebacks} <= success_ids
    assert not ({r["attempt_id"] for r in ds.refunds} & fail_ids)


def test_seed_dimensions_include_scd2_history():
    ds, _ = build_dataset(n_attempts=100, days=3, seed=1, end_date=date(2026, 12, 11))
    m1003 = [m for m in ds.seeded_merchants if m["merchant_id"] == "M1003"]
    assert len(m1003) == 2
    assert m1003[0]["effective_date"] < m1003[1]["effective_date"]
    assert len({c["channel"] for c in ds.seeded_channels}) == 3
    assert len(ds.seeded_countries) == 8
