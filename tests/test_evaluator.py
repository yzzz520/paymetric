"""Evaluator: result-set equivalence rules and the two-path comparison."""

from __future__ import annotations

from datetime import date

import pytest

from paymetric.nl2sql.evaluator import Evaluator, render_markdown, rows_equal, window_for

ANCHOR = date(2026, 12, 11)


def test_rows_equal_ignores_row_order():
    a = [(1, 0.5), (2, 0.25)]
    b = [(2, 0.25), (1, 0.5)]
    assert rows_equal(a, b)[0]


def test_rows_equal_uses_float_tolerance():
    assert rows_equal([(0.5,)], [(0.5 + 5e-7,)])[0]
    assert not rows_equal([(0.5,)], [(0.5 + 1e-3,)])[0]


def test_rows_equal_distinguishes_null_from_zero():
    ok, why = rows_equal([(None,)], [(0.0,)])
    assert not ok
    assert "NULL" in why


def test_rows_equal_requires_the_same_width_and_height():
    assert not rows_equal([(1, 2)], [(1,)])[0]
    assert not rows_equal([(1,)], [(1,), (1,)])[0]


def test_rows_equal_treats_int_and_float_as_the_same_number():
    assert rows_equal([(1,)], [(1.0,)])[0]


@pytest.mark.parametrize(
    "spec,expected",
    [
        ({"kind": "day_offset", "offset": 1}, ("2026-12-10", "2026-12-10")),
        ({"kind": "last_n", "n": 7}, ("2026-12-05", "2026-12-11")),
        ({"kind": "iso", "start": "2026-12-01", "end": "2026-12-02"}, ("2026-12-01", "2026-12-02")),
        ({"kind": "last_week"}, ("2026-11-30", "2026-12-06")),
        ({"kind": "month_to_date"}, ("2026-12-01", "2026-12-11")),
        ({"kind": "last_month"}, ("2026-11-01", "2026-11-30")),
    ],
)
def test_window_specs(spec, expected):
    w = window_for(spec, ANCHOR)
    assert (w.start, w.end) == expected


def test_window_spec_rejects_unknown_kind():
    with pytest.raises(ValueError, match="unknown window spec"):
        window_for({"kind": "fortnight"}, ANCHOR)


@pytest.fixture(scope="module")
def eval_report(warehouse, registry, settings, anchor):
    ev = Evaluator(warehouse, registry, settings.evals_path, anchor)
    return ev.compare()


def test_semantic_path_answers_every_answerable_case(eval_report):
    """Arm-C (template only, no knowledge grounding) must nail the schema-answerable
    cases and must *not* be able to answer the knowledge-dependent ones: those need
    a value slot ("Pix" → country/channel) the DSL does not carry."""
    sem = eval_report["semantic"]
    assert sem["valid_sql_rate_answerable"] == 1.0
    kb = sem["by_type"].get("kb_required", {"ex": 1.0, "total": 0, "passed": 0})
    non_kb_total = sem["total"] - kb["total"]
    non_kb_passed = sem["passed"] - kb["passed"]
    assert non_kb_total > 0
    assert non_kb_passed / non_kb_total >= 0.95
    if kb["total"]:
        assert kb["ex"] == 0.0, "kb_required cases should not be answerable without RAG"


def test_every_trap_case_is_rejected(eval_report):
    traps = [o for o in eval_report["semantic"]["by_type"].items() if o[0] == "trap"]
    assert traps and traps[0][1]["ex"] == 1.0


def test_retrieval_hit_rate_is_measured(eval_report):
    assert eval_report["semantic"]["retrieval_hit_rate"] == 1.0


def test_baseline_is_materially_worse(eval_report):
    assert eval_report["baseline"]["ex"] < eval_report["semantic"]["ex"]
    assert eval_report["delta"]["ex_gain_points"] > 50


def test_report_carries_stage_timings(eval_report):
    stages = eval_report["semantic"]["avg_stage_ms"]
    for key in ("retrieve", "plan", "compile", "validate", "execute"):
        assert key in stages


def test_markdown_rendering_contains_both_paths(eval_report):
    text = render_markdown(eval_report)
    assert "语义层 grounding" in text
    assert "baseline" in text
    assert "EX 增益" in text


def test_case_set_has_at_least_fifty_cases(warehouse, registry, settings, anchor):
    ev = Evaluator(warehouse, registry, settings.evals_path, anchor)
    assert len(ev.cases) >= 50
    types = {c["type"] for c in ev.cases}
    assert {"single_metric", "drilldown", "compare", "detail", "trap"} <= types
    assert sum(1 for c in ev.cases if c["expect"] == "reject") >= 8
