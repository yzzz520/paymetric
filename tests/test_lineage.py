"""Lineage extraction from the warehouse SQL."""

from __future__ import annotations

from paymetric.lineage import build_graph, lineage_of_statement, parse_sql_file


def test_parses_every_warehouse_file_without_errors(settings):
    graph = build_graph(str(settings.warehouse_dir))
    assert graph.parse_issues == []
    stats = graph.stats()
    assert stats["tables"] >= 18
    assert stats["table_edges"] > 20
    assert stats["column_edges"] > 100


def test_insert_select_maps_target_and_upstream():
    lin = lineage_of_statement(
        "INSERT INTO dws_x (a, b) SELECT s.col1, COUNT(*) FROM src_table s GROUP BY s.col1",
        file="t.sql",
    )
    assert lin is not None
    assert lin.target == "dws_x"
    assert lin.upstream == ["src_table"]
    assert lin.columns["a"][0].ref == "src_table.col1"


def test_column_lineage_traces_through_a_cte():
    sql = """
    INSERT INTO tgt (k, v)
    WITH ranked AS (
        SELECT d.k AS k, d.amount * 2 AS v FROM dwd d
    )
    SELECT k, MIN(v) FROM ranked GROUP BY k
    """
    lin = lineage_of_statement(sql)
    assert lin is not None
    assert lin.target == "tgt"
    assert "ranked" not in lin.upstream          # CTE is not a physical table
    assert lin.upstream == ["dwd"]
    assert lin.columns["k"][0].ref == "dwd.k"
    assert lin.columns["v"][0].ref == "dwd.amount"


def test_view_lineage_is_recorded_as_a_view_node(settings):
    graph = build_graph(str(settings.warehouse_dir))
    node = graph.node("v_sem_payment")
    assert node.kind == "view"
    upstream = graph.upstream_of("v_sem_payment")
    assert {"dwd_payment_attempt", "dim_merchant", "dim_channel", "dim_country"} <= set(upstream)


def test_column_lineage_of_semantic_view_keeps_both_sides_of_the_formula(settings):
    graph = build_graph(str(settings.warehouse_dir))
    sources = graph.columns_of("v_sem_payment")["cost_usd"]
    assert "dwd_payment_attempt.amount_usd" in sources
    assert "dim_channel.cost_rate" in sources


def test_metric_nodes_appear_and_are_affected_by_their_sources(settings, registry):
    graph = build_graph(str(settings.warehouse_dir), metrics=registry.all())
    assert "metric:pay_success_rate" in graph.nodes
    affected = graph.affected_metrics("dwd_payment_attempt")
    assert "pay_success_rate" in affected
    assert "refund_rate" in affected
    assert len(affected) == 8
    # the dashboard mart is not a metric source, so nothing hangs off it
    assert graph.affected_metrics("dws_pay_succ_1h") == []


def test_resolve_returns_both_directions(settings):
    graph = build_graph(str(settings.warehouse_dir))
    payload = graph.resolve("dws_pay_succ_1h")
    assert payload["table"] == "dws_pay_succ_1h"
    assert "dwd_payment_attempt" in payload["upstream"]
    assert "ads_pay_success_rate" in payload["downstream"]
    assert payload["column_edges"]


def test_unknown_node_raises(settings):
    graph = build_graph(str(settings.warehouse_dir))
    try:
        graph.resolve("no_such_table")
    except KeyError as exc:
        assert "no_such_table" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected KeyError")


def test_file_lineage_reports_statement_counts(settings):
    fl = parse_sql_file(settings.warehouse_dir / "40_dws.sql")
    assert fl.file == "40_dws.sql"
    assert fl.issues == []
    targets = {s.target for s in fl.statements}
    assert "dws_pay_succ_1h" in targets
    assert "dws_merchant_day" in targets


def test_create_table_columns_have_no_upstream_expression(settings):
    fl = parse_sql_file(settings.warehouse_dir / "10_ods.sql")
    ods = next(s for s in fl.statements if s.target == "ods_payment_event")
    assert ods.target_kind == "table"
    assert "attempt_id" in ods.columns
    assert ods.columns["attempt_id"] == []


def test_unqualified_columns_are_reported_as_unknown_not_guessed(settings):
    graph = build_graph(str(settings.warehouse_dir))
    stats = graph.stats()
    assert stats["unqualified_columns"] > 0
    unqualified = [e for e in graph.column_edges if e.src_table is None]
    assert all(e.src_ref.startswith("?.") for e in unqualified)
