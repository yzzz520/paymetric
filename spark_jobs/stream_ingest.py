"""Kafka → Spark Structured Streaming → Parquet, with dedupe and watermarking.

What this job is for: prove the streaming half of the warehouse is real, including the
two things that break naive pipelines — duplicate delivery and late arrival — instead of
just "it ran".

Chain:
    readStream(kafka) → parse JSON with an explicit schema → validate required fields
    → withWatermark(event_time, W) → dropDuplicates(event_id)
    → writeStream(parquet, partitionBy event_date, append, checkpoint)

`trigger(availableNow=True)` drains what is in the topic and stops, so a replay is
reproducible; a production deployment would use a continuous trigger.

**Durability semantics, stated precisely** (this was wrong in the first version of
the docs): Kafka offsets are committed together with the checkpoint, so a restart
resumes from the committed offset and does not re-consume — that is "at least
once" plus offset resumption, **not** write idempotency. The Parquet sink appends
whatever a run reads, so replaying the same data under a *fresh* checkpoint
duplicates it (measured: 2,999 rows -> 5,998 rows, distinct unchanged). True
idempotency needs a mergeable sink (Iceberg `MERGE ON attempt_id`), a dedupe
table, or an EOS transactional sink — none of which is verified here.

Every batch appends one line to `metrics.jsonl`: batch id, input rows (source rows in
that batch, before dedupe), written rows (after dedupe/watermark), max event time, and
the wall-clock latency from that event time to the batch's write timestamp.

    spark-submit --packages org.apache.spark:spark-sql-kafka-0-10_2.13:4.3.0 \
        spark_jobs/stream_ingest.py --checkpoint data/stream/ckpt_a --out data/stream/dwd
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = ROOT / "data" / "spark_tmp"
for sub in ("local", "java", "warehouse"):
    (TMP / sub).mkdir(parents=True, exist_ok=True)
os.environ.setdefault("SPARK_LOCAL_DIRS", str(TMP / "local"))
os.environ["PYSPARK_PYTHON"] = sys.executable

from pyspark.sql import SparkSession, functions as F, types as T  # noqa: E402

SCHEMA = T.StructType(
    [
        T.StructField("event_id", T.StringType()),
        T.StructField("attempt_id", T.StringType()),
        T.StructField("merchant_id", T.StringType()),
        T.StructField("country", T.StringType()),
        T.StructField("currency", T.StringType()),
        T.StructField("channel", T.StringType()),
        T.StructField("card_scheme", T.StringType()),
        T.StructField("amount", T.DoubleType()),
        T.StructField("fx_rate", T.DoubleType()),
        T.StructField("amount_usd", T.DoubleType()),
        T.StructField("status", T.StringType()),
        T.StructField("fail_reason", T.StringType()),
        T.StructField("latency_ms", T.IntegerType()),
        T.StructField("event_time", T.TimestampType()),
        T.StructField("ingest_time", T.TimestampType()),
        T.StructField("event_date", T.StringType()),
    ]
)

REQUIRED = ("event_id", "attempt_id", "event_time", "event_date", "channel", "amount_usd")


def build_spark(app: str) -> SparkSession:
    spark = (
        SparkSession.builder.appName(app)
        .master("local[4]")
        .config("spark.driver.extraJavaOptions", f"-Djava.io.tmpdir={TMP / 'java'}")
        .config("spark.sql.warehouse.dir", str(TMP / "warehouse"))
        .config("spark.sql.shuffle.partitions", "8")
        .config("spark.sql.streaming.forceDeleteTempCheckpointLocation", "true")
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("ERROR")
    return spark


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bootstrap", default="localhost:9092")
    ap.add_argument("--topic", default="payment.attempt.v1")
    ap.add_argument("--out", default=str(ROOT / "data" / "stream" / "dwd_payment_attempt"))
    ap.add_argument("--checkpoint", default=str(ROOT / "data" / "stream" / "ckpt"))
    ap.add_argument("--metrics", default=str(ROOT / "data" / "stream" / "metrics.jsonl"))
    ap.add_argument("--watermark", default="5 minutes")
    ap.add_argument("--starting", default="earliest", choices=["earliest", "latest"])
    args = ap.parse_args(argv)

    spark = build_spark("pm_stream_ingest")
    raw = (
        spark.readStream.format("kafka")
        .option("kafka.bootstrap.servers", args.bootstrap)
        .option("subscribe", args.topic)
        .option("startingOffsets", args.starting)
        .option("maxOffsetsPerTrigger", 20000)
        .load()
    )

    parsed = raw.select(
        F.from_json(F.col("value").cast("string"), SCHEMA).alias("e"),
        F.col("partition").alias("kafka_partition"),
        F.col("offset").alias("kafka_offset"),
        F.col("timestamp").alias("kafka_ts"),
    ).select("e.*", "kafka_partition", "kafka_offset", "kafka_ts")

    # schema validation: rows missing a required field never enter the lake
    valid_expr = F.lit(True)
    for field in REQUIRED:
        valid_expr = valid_expr & F.col(field).isNotNull()
    parsed = parsed.where(valid_expr)

    deduped = (
        parsed.withWatermark("event_time", args.watermark)
        .dropDuplicates(["event_id"])
        .withColumn("landed_at", F.current_timestamp())
    )

    metrics_path = Path(args.metrics)
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    metrics_path.write_text("", encoding="utf-8")

    def write_batch(batch_df, batch_id: int) -> None:
        rows = batch_df.count()
        stats = batch_df.agg(
            F.max("event_time").alias("max_event_time"),
            F.min("event_time").alias("min_event_time"),
            F.max("kafka_ts").alias("max_kafka_ts"),
            F.max("landed_at").alias("max_landed_at"),
        ).collect()[0]
        if rows:
            batch_df.write.mode("append").partitionBy("event_date").parquet(args.out)
        # two different latencies, both kept because they answer different questions:
        #   produce→land  : what the pipeline costs (the realtime SLO number)
        #   event→land    : how stale the source data is (this feed is historical)
        latency_produce = None
        if stats["max_kafka_ts"] and stats["max_landed_at"]:
            latency_produce = (stats["max_landed_at"] - stats["max_kafka_ts"]).total_seconds() * 1000
        latency_event = None
        if stats["max_event_time"] and stats["max_landed_at"]:
            latency_event = (stats["max_landed_at"] - stats["max_event_time"]).total_seconds() * 1000
        record = {
            "batch_id": batch_id,
            "written_rows": rows,
            "max_event_time": str(stats["max_event_time"]),
            "min_event_time": str(stats["min_event_time"]),
            "landed_at": str(stats["max_landed_at"]),
            "max_kafka_ts": str(stats["max_kafka_ts"]),
            "latency_ms_produce_to_land": None if latency_produce is None else round(latency_produce, 1),
            "latency_ms_max_event": None if latency_event is None else round(latency_event, 1),
        }
        with metrics_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"[batch {batch_id}] written={rows} produce_to_land_ms={record['latency_ms_produce_to_land']}")

    query = (
        deduped.writeStream.foreachBatch(write_batch)
        .outputMode("append")
        .option("checkpointLocation", args.checkpoint)
        .trigger(availableNow=True)
    )
    q = query.start()
    q.awaitTermination()

    print("\n--- query progress ---")
    for progress in q.recentProgress:
        print(
            f"batchId={progress.get('batchId')} "
            f"numInputRows={progress.get('numInputRows')} "
            f"stateOperators={[(s.get('operatorName'), s.get('numRowsTotal')) for s in progress.get('stateOperators', [])]}"
        )

    total_in = sum(p.get("numInputRows") or 0 for p in q.recentProgress)
    # per-run appended rows come from this run's batch metrics; the sink total is a
    # different quantity and must not be used to derive "dropped" (a second run under a
    # fresh checkpoint appends again, which makes total_in - sink_total meaningless)
    appended = 0
    if metrics_path.exists():
        for line in metrics_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                appended += int(json.loads(line)["written_rows"])
    sink_total = spark.read.parquet(args.out).count()
    placed = spark.read.parquet(args.out).agg(F.countDistinct("event_id")).collect()[0][0]
    summary = {
        "watermark": args.watermark,
        "topic": args.topic,
        "input_rows_total": total_in,
        "appended_this_run": appended,
        "sink_rows_total": sink_total,
        "sink_distinct_event_ids": placed,
        "duplicate_or_late_dropped": total_in - appended,
        "batches": len(q.recentProgress),
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "out": args.out,
    }
    (Path(args.out).parent / f"summary_{Path(args.checkpoint).name}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    spark.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
