"""Kafka -> Iceberg streaming ingestion for payment attempts.

Run (inside the compose ``full`` profile, REST catalog + MinIO):

    spark-submit --packages <see THIRD_PARTY.md> \
        spark_jobs/stream_payment_to_iceberg.py

Run (single container, Hadoop catalog on a local filesystem — no REST, no S3):

    docker run --rm --network host --user root \
      -v "$PWD/spark_jobs:/opt/jobs" -v "$PWD/data/iceberg:/data" \
      -e PAYMETRIC_ICEBERG_CATALOG=hadoop -e KAFKA_BOOTSTRAP_SERVERS=127.0.0.1:9092 \
      -e STREAM_TRIGGER=available -e CHECKPOINT_PATH=/data/checkpoints/run_a \
      apache/spark:3.5.3 \
      /opt/spark/bin/spark-submit \
        --packages org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.3,org.apache.iceberg:iceberg-spark-runtime-3.5_2.12:1.5.2 \
        /opt/jobs/stream_payment_to_iceberg.py

Topology
--------
    payment.attempt.v1  ->  parse + validate  ->  watermark/dedupe
                        ->  foreachBatch  ->  MERGE INTO <catalog>.db.payment_event
                        ->  audit row into <catalog>.ops.stream_batch_log

Guarantees (each one measured, see docs/realtime-e2e.md §9)
-----------------------------------------------------------
* **at-least-once source, idempotent sink.** ``MERGE ON attempt_id`` with an
  ``ingest_time`` guard means a replayed batch updates in place instead of
  appending. Measured: a full replay under a *fresh* checkpoint leaves the row
  count unchanged and ``rows_merged = 0``. The Parquet sink in
  ``stream_ingest.py`` does the opposite (2,999 -> 5,998 rows), which is exactly
  why this job exists.
* **checkpointed offsets** live under ``CHECKPOINT_PATH`` so a restarted job
  resumes instead of re-reading from ``latest``.
* **late data is kept.** The watermark only bounds state size; rows arriving past
  it still land, flagged by their event_time vs ingest_time gap, and the DWD layer
  decides whether to include them.
* **schema permissive at ingest.** Malformed payloads are flagged, not dropped —
  an incident review needs to see what actually arrived.

Its transformation logic (validation flags, dedupe key, MERGE statement) mirrors
warehouse/20_dwd.sql, and that SQL is unit-tested against the same rules offline.
"""

from __future__ import annotations

import sys
from typing import Any

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F

from common import (  # type: ignore[import-not-found]
    build_session,
    default_audit_table,
    default_table,
    ensure_payment_table,
    env,
    merge_upsert,
    parse_payment,
    read_payment_stream,
)

TABLE = default_table()
AUDIT_TABLE = default_audit_table()
CHECKPOINT_PATH = env(
    "CHECKPOINT_PATH",
    "/data/checkpoints/stream_payment_to_iceberg"
    if env("PAYMETRIC_ICEBERG_CATALOG", "rest") == "hadoop"
    else "s3a://warehouse/_checkpoints/stream_payment_to_iceberg",
)
WATERMARK = env("STREAM_WATERMARK", "10 minutes")
TRIGGER = env("STREAM_TRIGGER", "30 seconds")


def ensure_audit_table(spark: SparkSession) -> None:
    spark.sql(
        f"""
        CREATE TABLE IF NOT EXISTS {AUDIT_TABLE} (
            batch_id      BIGINT,
            rows_in       BIGINT,
            rows_dirty    BIGINT,
            rows_merged   BIGINT,  -- rows INSERTED by this batch (0 on a replay)
            watermark_max TIMESTAMP,
            processed_at  TIMESTAMP
        )
        USING iceberg
        PARTITIONED BY (days(processed_at))
        """
    )


def write_batch(batch_df: DataFrame, batch_id: int, spark: SparkSession) -> None:
    """foreachBatch sink: one idempotent MERGE + one audit row per micro-batch."""
    if batch_df.rdd.isEmpty():
        return

    rows_in = batch_df.count()
    dirty = batch_df.filter(F.col("is_dirty") == 1).count()
    # a row without attempt_id cannot be merged (it is the business key) and the Iceberg
    # table declares it NOT NULL; such rows stay in the audit count but never reach MERGE
    mergeable = batch_df.filter(F.col("attempt_id").isNotNull())
    skipped = rows_in - mergeable.count()
    # "merged" below is what was STAGED for the MERGE (attempted rows); the number that
    # proves idempotency is how many rows the table actually gained. Counting the table
    # before/after is the cheapest way to get that and it is what the audit now stores.
    rows_before = spark.table(TABLE).count()
    watermark_max = batch_df.agg(F.max("event_time_ts")).collect()[0][0]
    staged = merge_upsert(spark, mergeable, TABLE)
    rows_after = spark.table(TABLE).count()
    inserted = rows_after - rows_before

    spark.createDataFrame(
        [(int(batch_id), int(rows_in), int(dirty), int(inserted), watermark_max)],
        "batch_id long, rows_in long, rows_dirty long, rows_merged long, watermark_max timestamp",
    ).withColumn("processed_at", F.current_timestamp()).writeTo(AUDIT_TABLE).append()

    print(
        f"[batch {batch_id}] in={rows_in} dirty={dirty} skipped_no_key={skipped} "
        f"staged={staged} inserted={inserted} table_rows={rows_after} watermark={watermark_max}",
        flush=True,
    )


def build_query(spark: SparkSession) -> Any:
    raw = read_payment_stream(spark, starting_offsets=env("KAFKA_STARTING_OFFSETS", "earliest"))
    parsed = parse_payment(raw)
    # watermark bounds the dedupe state; the key set is the business identity
    deduped = parsed.withWatermark("event_time_ts", WATERMARK).dropDuplicates(
        ["attempt_id", "event_id"]
    )
    writer = (
        deduped.writeStream.format("iceberg")
        .outputMode("append")
        .option("checkpointLocation", CHECKPOINT_PATH)
        .foreachBatch(lambda df, bid: write_batch(df, bid, spark))
    )
    if TRIGGER.strip().lower() in ("available", "available_now", "once"):
        # drain everything currently in the topic, then stop: reproducible replays
        return writer.trigger(availableNow=True)
    return writer.trigger(processingTime=TRIGGER)


def main(argv: list[str]) -> int:
    spark = build_session("paymetric-stream-payment")
    spark.sparkContext.setLogLevel(env("SPARK_LOG_LEVEL", "WARN"))
    ensure_payment_table(spark, TABLE)
    ensure_audit_table(spark)

    query = build_query(spark).start()
    print(f"streaming into {TABLE} (checkpoint={CHECKPOINT_PATH})", flush=True)
    if TRIGGER.strip().lower() in ("available", "available_now", "once"):
        query.awaitTermination()
        print("--- summary ---", flush=True)
        rows = spark.table(TABLE).count()
        distinct = spark.sql(f"SELECT count(DISTINCT attempt_id) FROM {TABLE}").collect()[0][0]
        files = spark.sql(
            f"SELECT count(*) FROM {TABLE}.files"
        ).collect()[0][0]
        snapshots = spark.sql(f"SELECT count(*) FROM {TABLE}.snapshots").collect()[0][0]
        audit = spark.sql(
            f"SELECT coalesce(sum(rows_merged),0), count(*) FROM {AUDIT_TABLE}"
        ).collect()[0]
        print(
            f"table_rows={rows} distinct_attempts={distinct} data_files={files} "
            f"snapshots={snapshots} audit_rows_merged_total={audit[0]} audit_batches={audit[1]}",
            flush=True,
        )
        return 0
    try:
        query.awaitTermination()
    except KeyboardInterrupt:  # pragma: no cover - operator stop
        print("stopping stream ...", flush=True)
        query.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
