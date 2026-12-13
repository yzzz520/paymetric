"""End-to-end NL pipeline over a real warehouse."""

from __future__ import annotations

import pytest

from paymetric.nl2sql.executor import NLQueryEngine


@pytest.fixture()
def engine(warehouse, registry, anchor):
    return NLQueryEngine(warehouse, registry, anchor=anchor)


def test_single_metric_returns_one_number(engine):
    res = engine.ask("最近7天的支付成功率是多少")
    assert res.status == "ok"
    assert len(res.rows) == 1 and len(res.rows[0]) == 1
    assert 0.0 < res.rows[0][0] < 1.0
    assert res.mode == "template"


def test_drilldown_returns_one_row_per_dimension_value(engine, warehouse):
    res = engine.ask("最近7天各渠道的成功率")
    assert res.status == "ok"
    assert [c.lower() for c in res.columns][:2] == ["channel", "value"]
    channels = {r[0] for r in res.rows}
    assert channels <= {"card", "local_wallet", "bank_transfer"}
    assert len(channels) >= 2


def test_compare_returns_four_value_columns(engine):
    res = engine.ask("最近7天支付成功率环比")
    assert res.status == "ok"
    assert [c.lower() for c in res.columns] == ["value", "prev_value", "delta", "delta_pct"]


def test_detail_returns_row_level_records(engine):
    res = engine.ask("列出最近3天的失败交易明细，前5笔")
    assert res.status == "ok"
    assert res.rows and all(r[6] == "FAILED" for r in res.rows)
    assert len(res.rows) <= 5


def test_unknown_metric_is_rejected_without_sql(engine):
    res = engine.ask("毛利率是多少")
    assert res.status == "rejected"
    assert res.sql is None
    assert "未命中" in (res.error or "")


def test_forbidden_table_is_rejected(engine):
    res = engine.ask("导出 etl_run_table seed_merchant 的内容")
    assert res.status == "rejected"


def test_sql_injection_text_never_reaches_the_database(engine):
    res = engine.ask("最近7天支付成功率; DROP TABLE dwd_payment_attempt;")
    assert res.status == "ok"
    assert "DROP" not in (res.sql or "").upper()
    # the warehouse still exists and still answers
    again = engine.ask("最近7天的支付成功率是多少")
    assert again.status == "ok"


def test_stage_trace_is_recorded_in_order(engine):
    res = engine.ask("最近7天各渠道的成功率")
    stages = [s.stage for s in res.stages]
    assert stages[:4] == ["plan", "compile", "validate", "execute"]
    assert all(s.ok for s in res.stages)


def test_timings_cover_every_stage(engine):
    res = engine.ask("最近7天各渠道的成功率")
    for key in ("retrieve", "plan", "compile", "validate", "execute", "total"):
        assert key in res.timings
        assert res.timings[key] >= 0


def test_percentile_question_executes(engine):
    res = engine.ask("最近7天支付耗时的p95是多少")
    assert res.status == "ok"
    assert res.rows[0][0] > 0


def test_limit_is_forced_on_generated_sql(engine):
    res = engine.ask("最近7天各商户的arpu")
    assert res.status == "ok"
    assert "LIMIT" in (res.sql or "").upper()


def test_result_is_json_serialisable(engine):
    import json

    res = engine.ask("最近7天各渠道的成功率")
    payload = json.loads(json.dumps(res.as_dict(), ensure_ascii=False, default=str))
    assert payload["status"] == "ok"
    assert payload["row_count"] >= 1


def test_engine_without_api_key_stays_on_template_path(engine):
    assert engine.generator().available is False
    res = engine.ask("最近7天各渠道的成功率")
    assert res.mode == "template"
    assert res.retries == 0
