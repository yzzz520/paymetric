"""SQL validator: the read-only fence around anything a model produces."""

from __future__ import annotations

import pytest

from paymetric.nl2sql.validator import SQLValidator, validate_sql

VALID = (
    "SELECT country, COUNT(*) AS c FROM v_sem_payment "
    "GROUP BY country"
)


def test_accepts_a_plain_aggregate_and_appends_limit():
    v = validate_sql(VALID, max_rows=100)
    assert v.ok
    assert v.forced_limit
    assert v.sql.rstrip().endswith("LIMIT 100")
    assert v.tables == ["v_sem_payment"]


def test_keeps_an_explicit_limit():
    v = validate_sql(VALID + " LIMIT 5", max_rows=100)
    assert v.ok
    assert not v.forced_limit


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM dwd_payment_attempt",
        "UPDATE dwd_payment_attempt SET status = 'SUCCESS'",
        "DROP TABLE dwd_payment_attempt",
        "INSERT OR REPLACE INTO dim_country (country) VALUES ('XX')",
        "ALTER TABLE dim_country ADD COLUMN x TEXT",
        "PRAGMA table_info(dwd_payment_attempt)",
    ],
)
def test_rejects_every_mutation_shape(sql):
    v = validate_sql(sql)
    assert not v.ok
    assert v.reasons


def test_rejects_stacked_statements():
    v = validate_sql("SELECT 1; DROP TABLE dwd_payment_attempt;")
    assert not v.ok
    assert any("DROP" in r or "1 条语句" in r for r in v.reasons)


def test_rejects_two_read_only_statements():
    v = validate_sql("SELECT 1; SELECT 2")
    assert not v.ok
    assert any("1 条语句" in r for r in v.reasons)


def test_rejects_non_whitelisted_table():
    v = validate_sql("SELECT COUNT(*) FROM seed_merchant")
    assert not v.ok
    assert any("seed_merchant" in r for r in v.reasons)


def test_rejects_system_catalog_access():
    v = validate_sql("SELECT name FROM sqlite_master")
    assert not v.ok


def test_rejects_cross_join_and_conditonless_join():
    cross = validate_sql(
        "SELECT a.attempt_id FROM v_sem_payment a CROSS JOIN dim_country b"
    )
    assert not cross.ok
    naked = validate_sql(
        "SELECT a.attempt_id FROM v_sem_payment a JOIN dim_country b"
    )
    assert not naked.ok


def test_accepts_a_proper_join():
    v = validate_sql(
        "SELECT c.country_name, COUNT(*) FROM v_sem_payment s "
        "JOIN dim_country c ON c.country = s.country GROUP BY c.country_name"
    )
    assert v.ok


def test_unknown_column_is_caught_when_a_warehouse_is_supplied(warehouse):
    v = SQLValidator(warehouse=warehouse).validate(
        "SELECT nonsense_col FROM v_sem_payment"
    )
    assert not v.ok
    assert any("nonsense_col" in r for r in v.reasons)


def test_projection_aliases_are_not_treated_as_missing_columns(warehouse):
    v = SQLValidator(warehouse=warehouse).validate(
        "WITH base AS (SELECT country, COUNT(*) AS value FROM v_sem_payment GROUP BY country) "
        "SELECT * FROM base"
    )
    assert v.ok, v.reasons


def test_string_literals_do_not_trip_the_keyword_filter():
    v = validate_sql(
        "SELECT COUNT(*) FROM v_sem_payment WHERE fail_reason = 'drop table request'"
    )
    assert v.ok


def test_comments_do_not_hide_a_mutation():
    v = validate_sql("SELECT 1 /* keep */; DELETE FROM dim_country")
    assert not v.ok


def test_empty_sql_is_rejected():
    assert not validate_sql("   ").ok
