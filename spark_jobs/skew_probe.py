"""Data-skew probe: naive groupBy vs two-phase salted aggregation, measured per task.

The feed deliberately sends ~62% of traffic through one channel, so `groupBy(channel)`
has three keys and one task carries most of the rows. The salted plan spreads work first
(`salt = pmod(hash(merchant_id), 8)`) and re-aggregates the partial sums.

How the numbers are obtained (no UI, no listener — PySpark's SparkContext does not expose
`addSparkListener`, and this box cannot serve the Spark UI reliably):

* `repartition(<grouping keys>)` fixes the physical layout that the aggregate will read;
* `mapPartitionsWithIndex` then reports, **from inside each task**, how many rows it got
  and how long it ran. Rows per task therefore come from the engine's own partitioning,
  and the duration is measured inside the task, not around the job call.

Three repetitions each; medians reported (single runs on a laptop are noisy).

    python spark_jobs/skew_probe.py --input data/stream/dwd_run2 --reps 3
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = ROOT / "data" / "spark_tmp"
for sub in ("local", "java", "warehouse"):
    (TMP / sub).mkdir(parents=True, exist_ok=True)
os.environ.setdefault("SPARK_LOCAL_DIRS", str(TMP / "local"))
# PySpark's launcher writes spark-class-launcher-output-*.txt into %TEMP%; that path is
# denied for this sandbox's Python children, so TMP/TEMP are redirected before the import.
os.environ["TMP"] = str(TMP / "java")
os.environ["TEMP"] = str(TMP / "java")
os.environ["PYSPARK_PYTHON"] = sys.executable

from pyspark.sql import SparkSession, functions as F  # noqa: E402


def build_spark() -> SparkSession:
    spark = (
        SparkSession.builder.appName("pm_skew_probe")
        .master("local[8]")
        .config("spark.driver.extraJavaOptions", f"-Djava.io.tmpdir={TMP / 'java'}")
        .config("spark.sql.warehouse.dir", str(TMP / "warehouse"))
        .config("spark.sql.shuffle.partitions", "8")
        .config("spark.sql.adaptive.enabled", "false")
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("ERROR")
    return spark


def partition_stats(df, label: str) -> dict:
    """Rows and in-task duration for every partition of ``df``."""
    import time as _t

    def probe(index, rows):
        t0 = _t.perf_counter()
        n = 0
        for _ in rows:
            n += 1
        yield (index, n, (_t.perf_counter() - t0) * 1000)

    stats = df.rdd.mapPartitionsWithIndex(probe, preservesPartitioning=True).collect()
    rows = [s[1] for s in stats]
    durations = [s[2] for s in stats]
    return {
        "label": label,
        "tasks": len(stats),
        "rows_total": sum(rows),
        "rows_min": min(rows),
        "rows_median": statistics.median(rows),
        "rows_max": max(rows),
        "skew_ratio_max_over_median": round(max(rows) / statistics.median(rows), 2)
        if statistics.median(rows)
        else None,
        "task_ms_max": round(max(durations), 2),
        "task_ms_median": round(statistics.median(durations), 2),
        "per_task": [{"task": s[0], "rows": s[1], "ms": round(s[2], 2)} for s in stats],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=str(ROOT / "data" / "stream" / "dwd_run2"))
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--salt", type=int, default=8)
    ap.add_argument("--out", default=str(ROOT / "data" / "stream" / "skew.json"))
    args = ap.parse_args(argv)

    spark = build_spark()
    df = spark.read.parquet(args.input).select("channel", "merchant_id", "amount_usd").cache()
    total = df.count()
    dist = {row["channel"]: row["count"] for row in df.groupBy("channel").count().collect()}

    def naive_agg():
        return df.groupBy("channel").agg(
            F.count("*").alias("n"), F.round(F.sum("amount_usd"), 2).alias("amt")
        )

    def salted_agg():
        salted = df.withColumn("salt", F.pmod(F.hash("merchant_id"), F.lit(args.salt)))
        partial = salted.groupBy("channel", "salt").agg(
            F.count("*").alias("n"), F.sum("amount_usd").alias("amt")
        )
        return partial.groupBy("channel").agg(
            F.sum("n").alias("n"), F.round(F.sum("amt"), 2).alias("amt")
        )

    runs: dict[str, list[dict]] = {"naive": [], "salted": []}
    wall: dict[str, list[float]] = {"naive": [], "salted": []}
    results: dict[str, dict] = {}

    for _ in range(args.reps):
        # naive: physical layout = group by the skewed key itself
        t0 = time.perf_counter()
        runs["naive"].append(partition_stats(df.repartition("channel"), "repartition(channel)"))
        out = naive_agg().orderBy("channel").collect()
        wall["naive"].append((time.perf_counter() - t0) * 1000)
        results["naive"] = {r["channel"]: [r["n"], float(r["amt"])] for r in out}

        t0 = time.perf_counter()
        salted_df = df.withColumn("salt", F.pmod(F.hash("merchant_id"), F.lit(args.salt)))
        runs["salted"].append(
            partition_stats(salted_df.repartition("channel", "salt"), "repartition(channel,salt)")
        )
        out = salted_agg().orderBy("channel").collect()
        wall["salted"].append((time.perf_counter() - t0) * 1000)
        results["salted"] = {r["channel"]: [r["n"], float(r["amt"])] for r in out}

    def med(values):
        return round(statistics.median(values), 2) if values else None

    plans = {}
    for name in ("naive", "salted"):
        last = runs[name][-1]
        plans[name] = {
            "wall_ms_median": med(wall[name]),
            "wall_ms_all": [round(w, 1) for w in wall[name]],
            "tasks": last["tasks"],
            "rows_total": last["rows_total"],
            "rows_min": last["rows_min"],
            "rows_median": last["rows_median"],
            "rows_max": last["rows_max"],
            "skew_ratio_max_over_median": last["skew_ratio_max_over_median"],
            "task_ms_max": last["task_ms_max"],
            "task_ms_median": last["task_ms_median"],
            "rows_max_over_reps": [r["rows_max"] for r in runs[name]],
            "task_ms_max_over_reps": [r["task_ms_max"] for r in runs[name]],
            "per_task": last["per_task"],
        }

    report = {
        "input": args.input,
        "rows": total,
        "channel_distribution": dist,
        "hotspot_share": round(max(dist.values()) / total, 4) if dist else None,
        "salt_buckets": args.salt,
        "reps": args.reps,
        "spark_master": "local[8]",
        "shuffle_partitions": 8,
        "plans": plans,
        "results_identical": results["naive"] == results["salted"],
        "aggregate": results["naive"],
    }
    report["wall_speedup_salted_vs_naive"] = (
        round(plans["naive"]["wall_ms_median"] / plans["salted"]["wall_ms_median"], 2)
        if plans["salted"]["wall_ms_median"]
        else None
    )
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    spark.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
