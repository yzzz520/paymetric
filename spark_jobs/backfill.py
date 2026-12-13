"""Batch backfill: replay a JSONL extract of payment attempts into Iceberg.

    spark-submit --packages <see THIRD_PARTY.md> spark_jobs/backfill.py

Why a separate job instead of re-publishing to Kafka: a backfill must not compete
with live traffic for consumer lag, and it must be re-runnable. Both goals are met
by reading a file and issuing the same idempotent MERGE the streaming sink uses —
so a backfill that overlaps already-ingested days leaves the table unchanged
instead of doubling the rows.

Default input is ``$BACKFILL_INPUT`` (a JSONL file inside the container). Optional
``BACKFILL_FROM`` / ``BACKFILL_TO`` (YYYY-MM-DD) restrict the replay window.
"""

from __future__ import annotations

import sys

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

from common import (  # type: ignore[import-not-found]
    build_session,
    ensure_payment_table,
    env,
    merge_upsert,
    parse_payment,
)

TABLE = env("ICEBERG_ODS_TABLE", "paymetric.ods.payment_event")
INPUT = env("BACKFILL_INPUT", "/opt/bitnami/spark/seed/payment_sample.jsonl")


def load_input(spark: SparkSession, path: str):
    """Read JSONL with the same envelope the stream sees, so one parser serves both."""
    return spark.read.text(path).select(F.col("value"))


def main(argv: list[str]) -> int:
    spark = build_session("paymetric-backfill")
    spark.sparkContext.setLogLevel(env("SPARK_LOG_LEVEL", "WARN"))
    ensure_payment_table(spark, TABLE)

    raw = load_input(spark, INPUT)
    parsed = parse_payment(raw)

    window_from = env("BACKFILL_FROM", "")
    window_to = env("BACKFILL_TO", "")
    scoped = parsed
    if window_from:
        scoped = scoped.filter(F.col("event_date") >= F.lit(window_from).cast("date"))
    if window_to:
        scoped = scoped.filter(F.col("event_date") <= F.lit(window_to).cast("date"))

    total = scoped.count()
    print(f"backfill input rows={total} from={window_from or '-'} to={window_to or '-'}", flush=True)
    if total == 0:
        print("nothing to backfill", flush=True)
        return 0

    # one merge for the whole replay: the sink collapses duplicates per attempt
    merged = merge_upsert(spark, scoped, TABLE)
    dirty = scoped.filter(F.col("is_dirty") == 1).count()
    print(f"backfill merged={merged} dirty_flagged={dirty}", flush=True)

    spark.sql(
        f"SELECT count(*) AS rows, count(DISTINCT attempt_id) AS attempts, "
        f"min(event_date) AS first_day, max(event_date) AS last_day FROM {TABLE}"
    ).show(truncate=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
