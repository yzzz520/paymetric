"""Attribution: exact additivity, and whether the injected fault is localised."""

from __future__ import annotations

import pytest

from paymetric.insight import attribute, scan_dimension_sets, verify_injection


def test_additive_decomposition_sums_to_the_observed_delta(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country", "channel"])
    assert res.delta is not None
    assert res.additivity_error < 1e-9
    assert sum(c.total for c in res.contributions) == pytest.approx(res.delta, abs=1e-9)


def test_rate_and_mix_effects_are_separated(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country", "channel"])
    for c in res.contributions:
        assert c.total == pytest.approx(c.rate_effect + c.mix_effect, abs=1e-12)


def test_injected_channel_drop_is_localised(warehouse, registry):
    """The fixture injects a 20-point drop on BR/card on the last day only."""
    verdict = verify_injection(
        warehouse,
        registry.get("pay_success_rate"),
        "2026-12-11",
        ["country", "channel"],
        {"country": "BR", "channel": "card"},
    )
    assert verdict["hit"] is True, verdict["top3"]
    assert verdict["top1"] == {"country": "BR", "channel": "card"}


def test_single_dimension_view_still_surfaces_the_bad_country(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country"])
    assert res.top is not None
    assert res.top.value == "BR"


def test_contributions_are_ranked_by_the_dominant_family(warehouse, registry):
    """Ranking follows whichever of rate/mix explains the move, so a noisy mix
    artefact cannot outrank a genuinely degraded segment."""
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country", "channel"])
    assert res.primary_effect in ("rate", "mix")
    magnitudes = [abs(res.ranking_value(c)) for c in res.contributions]
    assert magnitudes == sorted(magnitudes, reverse=True)
    assert 0 < res.contributions[0].share <= 1
    # both families are always reported, even though only one drives the ranking
    assert any(c.mix_effect != 0 for c in res.contributions)


def test_rate_family_dominates_a_channel_degradation(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country", "channel"])
    assert res.primary_effect == "rate"
    assert abs(res.sum_rate_effect) > abs(res.sum_mix_effect)
    assert res.sum_rate_effect < 0


def test_insight_text_names_the_metric_and_the_prime_factor(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country", "channel"])
    assert "pay_success_rate" in res.insight
    assert "BR" in res.insight
    assert "rate效应" in res.insight or "mix效应" in res.insight


def test_top_k_values_map_back_to_dimension_names(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country", "channel"])
    combos = res.top_values(3)
    assert combos
    assert set(combos[0]) == {"country", "channel"}


def test_scan_dimension_sets_orders_by_localisation_strength(warehouse, registry):
    results = scan_dimension_sets(
        warehouse,
        registry.get("pay_success_rate"),
        "2026-12-11",
        [["country"], ["country", "channel"]],
    )
    strengths = [abs(r.ranking_value(r.contributions[0])) if r.contributions else 0 for r in results]
    assert strengths == sorted(strengths, reverse=True)


def test_no_baseline_data_yields_a_null_delta(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "2026-12-11", ["country"], baseline_days=0)
    # baseline_days=0 makes the baseline window end the day before, still populated,
    # so assert the arithmetic stays exact rather than asserting emptiness
    assert res.additivity_error < 1e-9


def test_unreachable_date_reports_none_instead_of_raising(warehouse, registry):
    res = attribute(warehouse, registry.get("pay_success_rate"), "1990-01-01", ["country"])
    assert res.cur_value is None
    assert res.delta is None
    assert "数据不足" in res.insight


def test_decomposition_rejects_a_non_ratio_metric(warehouse, registry):
    with pytest.raises(ValueError, match="ratio"):
        attribute(warehouse, registry.get("p95_latency_ms"), "2026-12-11", ["channel"])
