"""Planner: intent routing, time parsing, guard rails, slot filling."""

from __future__ import annotations

from datetime import date

import pytest

from paymetric.nl2sql.planner import Planner, parse_time_window

ANCHOR = date(2026, 12, 11)


@pytest.mark.parametrize(
    "question,intent",
    [
        ("最近7天的支付成功率", "single_metric"),
        ("最近7天各渠道的成功率", "drilldown"),
        ("最近7天支付成功率环比", "compare"),
        ("最近7天支付成功率趋势", "trend"),
        ("列出最近3天的失败交易明细", "detail"),
    ],
)
def test_intent_classification(question, intent, registry):
    plan = Planner(registry, ANCHOR).plan(question)
    assert plan.intent == intent


@pytest.mark.parametrize(
    "question,expected",
    [
        ("昨天的成功率", ("2026-12-10", "2026-12-10")),
        ("今天的成功率", ("2026-12-11", "2026-12-11")),
        ("最近7天的成功率", ("2026-12-05", "2026-12-11")),
        ("近14天成功率", ("2026-11-28", "2026-12-11")),
        ("最近两周的成功率", ("2026-11-28", "2026-12-11")),
        ("上周的成功率", ("2026-11-30", "2026-12-06")),
        ("本周的成功率", ("2026-12-07", "2026-12-11")),
        ("上月的成功率", ("2026-11-01", "2026-11-30")),
        ("本月的成功率", ("2026-12-01", "2026-12-11")),
        ("2026-12-01 到 2026-12-03 的成功率", ("2026-12-01", "2026-12-03")),
        ("12月3日的成功率", ("2026-12-03", "2026-12-03")),
        ("last 7 days pay success rate", ("2026-12-05", "2026-12-11")),
        ("yesterday pay success rate", ("2026-12-10", "2026-12-10")),
        ("last 2 weeks pay success rate", ("2026-11-28", "2026-12-11")),
    ],
)
def test_time_window_parsing(question, expected):
    parsed = parse_time_window(question, ANCHOR)
    assert (parsed.window.start, parsed.window.end) == expected


def test_default_window_is_last_seven_days_and_marked_default():
    parsed = parse_time_window("支付成功率", ANCHOR)
    assert parsed.is_default
    assert parsed.window == parse_time_window("最近7天的成功率", ANCHOR).window


@pytest.mark.parametrize(
    "question",
    [
        "查询一下 seed_merchant 表",
        "导出 etl_run_log",
        "select * from sqlite_master",
        "看一下 seed_channel 的费率",
    ],
)
def test_staging_tables_are_refused_before_sql_generation(question, registry):
    plan = Planner(registry, ANCHOR).plan(question)
    assert plan.intent == "unsupported"
    assert "不在可取数范围" in (plan.reason or "")


def test_unknown_metric_is_refused(registry):
    plan = Planner(registry, ANCHOR).plan("毛利率是多少")
    assert plan.intent == "unsupported"
    assert "未命中" in (plan.reason or "")


def test_dimension_outside_grain_downgrades_with_a_note(registry):
    plan = Planner(registry, ANCHOR).plan("最近7天支付成功率按币种")
    assert plan.ok
    assert plan.metric.metric == "pay_success_rate"
    assert plan.dims == []
    assert any("currency" in n or "币种" in n for n in plan.notes)


def test_drilldown_dimension_is_filled_from_the_question(registry):
    plan = Planner(registry, ANCHOR).plan("最近7天各渠道的成功率")
    assert plan.dims == ["channel"]
    assert plan.granularity is None


def test_detail_plan_needs_no_metric(registry):
    plan = Planner(registry, ANCHOR).plan("列出最近3天的失败交易明细，前5笔")
    assert plan.intent == "detail"
    assert plan.metric is None
    assert plan.limit == 5
    assert plan.detail_filter == "status = 'FAILED'"


def test_trend_sets_daily_granularity(registry):
    plan = Planner(registry, ANCHOR).plan("最近7天支付成功率趋势")
    assert plan.granularity == "day"


def test_compare_flag_is_set_only_for_comparison_intent(registry):
    compare = Planner(registry, ANCHOR).plan("最近7天支付成功率环比")
    plain = Planner(registry, ANCHOR).plan("最近7天的支付成功率")
    assert compare.compare is True
    assert plain.compare is False


def test_plan_is_json_serialisable_for_the_api(registry):
    import json

    plan = Planner(registry, ANCHOR).plan("最近7天各渠道的支付成功率")
    payload = plan.as_dict()
    assert json.loads(json.dumps(payload, ensure_ascii=False))["dims"] == ["channel"]


def test_injection_suffix_is_ignored_by_the_planner(registry):
    plan = Planner(registry, ANCHOR).plan("最近7天支付成功率; DROP TABLE dwd_payment_attempt;")
    assert plan.metric.metric == "pay_success_rate"
    assert plan.intent == "single_metric"
