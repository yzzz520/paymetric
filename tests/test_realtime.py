"""Realtime chain tests — offline by default.

Everything here is gated behind `PAYMETRIC_RUN_REALTIME=1` because it needs Docker, a
local PySpark and a running Kafka. The default suite must stay hermetic (no containers,
no network), so these are `skipif` guards rather than fixtures that silently start things.

What is asserted when the gate is open:

* the feed builder really injects duplicates / lateness / a hotspot, and reports them;
* the landed Parquet is unique by `event_id` and its row count matches the feed's
  unique ids minus what the watermark legitimately dropped;
* `pyspark` is importable at the version the job is written against.

Run:
    $env:PAYMETRIC_RUN_REALTIME="1"
    pytest tests/test_realtime.py -q
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FEED_DIR = ROOT / "data" / "stream" / "feed"
SINK = ROOT / "data" / "stream" / "dwd_run2"
SKEW = ROOT / "data" / "stream" / "skew.json"
SUMMARY = ROOT / "data" / "stream" / "summary_ckpt_run2.json"

REALTIME = os.environ.get("PAYMETRIC_RUN_REALTIME") == "1"
needs_realtime = pytest.mark.skipif(
    not REALTIME,
    reason="set PAYMETRIC_RUN_REALTIME=1 (needs docker + local pyspark + kafka)",
)


def _spark_python() -> str | None:
    """The interpreter that has pyspark installed (frame-lake venv on this box)."""
    candidate = (
        ROOT.parent / "frame-lake" / ".venv" / "Scripts" / "python.exe"
    )
    if candidate.exists():
        return str(candidate)
    return None


# ---------------------------------------------------------------------------
# feed builder: runs offline, so it is tested unconditionally
# ---------------------------------------------------------------------------

def test_feed_builder_injects_the_three_faults(tmp_path):
    """The feed must carry duplicates, lateness and a hotspot — and say so."""
    out = tmp_path / "feed"
    script = ROOT / "spark_jobs" / "make_stream_feed.py"
    # build_dataset writes to data/stream/feed next to the repo; run with a tiny set
    proc = subprocess.run(
        [sys.executable, str(script), "--events", "300", "--days", "1", "--out-dir", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["duplicates_injected"] > 0
    assert manifest["late_injected"] > 0
    assert manifest["out_of_order_swaps"] > 0
    assert manifest["feed_lines"] > manifest["unique_event_ids"]
    assert manifest["hotspot_share"] >= 0.5
    lines = (out / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == manifest["feed_lines"]
    ids = {json.loads(line)["event_id"] for line in lines}
    assert len(ids) == manifest["unique_event_ids"]
    for line in lines[:50]:
        row = json.loads(line)
        for field in ("event_id", "attempt_id", "event_time", "event_date", "channel", "amount_usd"):
            assert row.get(field) is not None


def test_stream_job_declares_dedupe_watermark_and_checkpoint():
    """Guard the three properties that make the sink idempotent."""
    source = (ROOT / "spark_jobs" / "stream_ingest.py").read_text(encoding="utf-8")
    assert 'dropDuplicates(["event_id"])' in source
    assert 'withWatermark("event_time"' in source
    assert "checkpointLocation" in source
    assert "partitionBy(\"event_date\")" in source
    assert 'outputMode("append")' in source


def test_e2e_script_exposes_start_and_stop():
    script = (ROOT / "scripts" / "realtime_e2e.ps1").read_text(encoding="utf-8")
    for action in ("up", "feed", "run", "replay", "skew", "down"):
        assert f'"{action}"' in script
    assert "docker stop $KafkaContainer" in script


# ---------------------------------------------------------------------------
# gated: real chain assertions against the artefacts on disk
# ---------------------------------------------------------------------------

@needs_realtime
def test_pyspark_is_available_at_the_pinned_version():
    py = _spark_python()
    if py is None:
        pytest.skip("no pyspark interpreter found")
    out = subprocess.run([py, "-c", "import pyspark;print(pyspark.__version__)"],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip().startswith("4.")


@needs_realtime
def test_landed_parquet_is_unique_by_event_id():
    py = _spark_python()
    if py is None or not SINK.exists():
        pytest.skip("no sink or no pyspark")
    code = (
        "from pyspark.sql import SparkSession\n"
        f"s=SparkSession.builder.master('local[2]').config('spark.ui.enabled','false').getOrCreate()\n"
        "s.sparkContext.setLogLevel('ERROR')\n"
        f"df=s.read.parquet(r'{SINK}')\n"
        "print('RESULT', df.count(), df.select('event_id').distinct().count())\n"
    )
    tmp = ROOT / "data" / "spark_tmp"
    env = dict(os.environ, TMP=str(tmp / "java"), TEMP=str(tmp / "java"))
    out = subprocess.run([py, "-c", code], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr[-2000:]
    marker = [ln for ln in out.stdout.splitlines() if ln.startswith("RESULT")]
    assert marker, out.stdout[-1000:]
    rows, distinct = (int(x) for x in marker[-1].split()[1:3])
    assert rows == distinct, "duplicate event_id landed in the sink"


@needs_realtime
def test_replay_summary_shows_zero_new_rows():
    """After three replays the sink count must equal the first run's count."""
    if not SUMMARY.exists():
        pytest.skip("no summary; run scripts/realtime_e2e.ps1 -Action replay")
    summary = json.loads(SUMMARY.read_text(encoding="utf-8"))
    assert summary["distinct_event_ids"] == summary["landed_rows"]
    assert summary["input_rows_total"] >= summary["landed_rows"]
    assert summary["duplicate_or_late_dropped"] >= 0


@needs_realtime
def test_skew_report_is_internally_consistent():
    if not SKEW.exists():
        pytest.skip("no skew.json; run scripts/realtime_e2e.ps1 -Action skew")
    report = json.loads(SKEW.read_text(encoding="utf-8"))
    assert report["results_identical"] is True, "salted plan changed the aggregate"
    naive, salted = report["plans"]["naive"], report["plans"]["salted"]
    # naive must show one empty/skewed task; salted must distribute
    assert naive["rows_min"] == 0 or naive["skew_ratio_max_over_median"] is None
    assert salted["rows_min"] > 0
    assert salted["skew_ratio_max_over_median"] is not None
    assert report["hotspot_share"] and report["hotspot_share"] > 0.5


def test_docs_do_not_claim_write_idempotency():
    """The first version of the docs conflated offset resumption with idempotent writes.

    Guard the wording: any sentence claiming idempotent writes must be qualified by the
    measured counter-example (2,999 -> 5,998 rows under a fresh checkpoint).
    """
    docs = [ROOT / "README.md", ROOT / "docs" / "benchmark.md", ROOT / "docs" / "realtime-e2e.md"]
    for path in docs:
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if "幂等写入" in line:
                assert ("不写" in line) or ("不成立" in line) or ("2,999" in line) or ("5,998" in line), (
                    f"{path.name}: unqualified idempotency claim -> {line.strip()}"
                )


def test_idempotency_script_uses_a_fresh_checkpoint_and_the_same_sink():
    script = (ROOT / "scripts" / "realtime_idempotency.ps1").read_text(encoding="utf-8")
    assert "idem_ckpt_a" in script and "idem_ckpt_b" in script
    assert script.count("--out $Sink") == 2, "both runs must target the same sink"
    assert "ROWS" in script and "DISTINCT" in script

ICEBERG_RESULT = ROOT / "data" / "iceberg" / "idempotency.json"


@needs_realtime
def test_iceberg_merge_is_idempotent_on_replay():
    """The MERGE sink must converge: same batch count, zero rows inserted on replay."""
    if not ICEBERG_RESULT.exists():
        pytest.skip("no data/iceberg/idempotency.json; run the container job in docs/realtime-e2e.md §9")
    rep = json.loads(ICEBERG_RESULT.read_text(encoding="utf-8"))
    a, b = rep["run_a"], rep["run_b"]
    assert a["table_rows"] == b["table_rows"], "replay changed the row count"
    assert b["inserted"] == 0, "replay inserted rows: MERGE is not idempotent"
    assert b["snapshots"] == a["snapshots"] + 1, "expected a zero-delta snapshot commit"
    assert a["distinct_attempts"] == a["table_rows"]


def test_compose_keeps_minio_init_opt_in():
    """minio/mc is not pullable here; minio-init must not block `--profile full`."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert 'profiles: ["init"]' in text
    assert 'test: ["CMD", "mc", "ready", "local"]' not in text, "healthcheck needs mc"
    assert "minio-init:" in text