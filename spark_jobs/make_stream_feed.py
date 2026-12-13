"""Build the Kafka feed file: real generated events + the three faults we must survive.

Reuses `paymetric.events.build_dataset` (same generator as the batch warehouse), then
adds exactly what a real stream carries and a batch file does not:

* **duplicate `event_id`** — the at-least-once reality of any producer restart;
* **out-of-order `event_time`** — swaps inside a small window;
* **late events** — ingest_time pushed hours past event_time;
* **a hotspot** — one channel holds ~60% of traffic, so the downstream aggregate has
  something to skew on (needed by `skew_probe.py`).

Output: `data/stream/feed/events.jsonl`, one JSON object per line, and a manifest with
the counts used later to check the dedupe.

    python spark_jobs/make_stream_feed.py --events 6000 --hotspot card
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from paymetric.events import build_dataset  # noqa: E402
from paymetric.events.defects import DefectConfig  # noqa: E402

OUT_DIR = ROOT / "data" / "stream" / "feed"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", type=int, default=6000)
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261211)
    ap.add_argument("--dup-rate", type=float, default=0.04)
    ap.add_argument("--late-rate", type=float, default=0.03)
    ap.add_argument("--ooo-rate", type=float, default=0.05)
    ap.add_argument("--hotspot", default="card", help="channel that gets ~60% of traffic")
    ap.add_argument("--hotspot-share", type=float, default=0.60)
    ap.add_argument("--out-dir", default=str(OUT_DIR), help="where events.jsonl + manifest.json go")
    args = ap.parse_args(argv)

    # the generator's own defect pass is left off: this job injects its own, so the
    # manifest below is the single source of truth for what is in the feed
    ds, _ = build_dataset(
        n_attempts=args.events,
        days=args.days,
        seed=args.seed,
        defects=DefectConfig(
            duplicate_rate=0.0,
            late_rate=0.0,
            out_of_order_rate=0.0,
            dirty_rate=0.0,
        ),
    )
    rows = [dict(r) for r in ds.payments]
    rng = random.Random(args.seed)

    # 1) hotspot: rewrite channel for a share of non-hotspot rows
    n_hot_target = int(len(rows) * args.hotspot_share)
    current_hot = sum(1 for r in rows if r["channel"] == args.hotspot)
    for row in rows:
        if current_hot >= n_hot_target:
            break
        if row["channel"] != args.hotspot:
            row["channel"] = args.hotspot
            current_hot += 1

    # 2) out-of-order: swap event_time inside neighbouring pairs
    n_ooo = int(len(rows) * args.ooo_rate)
    for _ in range(n_ooo):
        i = rng.randrange(len(rows) - 1)
        rows[i]["event_time"], rows[i + 1]["event_time"] = (
            rows[i + 1]["event_time"],
            rows[i]["event_time"],
        )

    # 3) late: push ingest_time hours past event_time
    n_late = int(len(rows) * args.late_rate)
    late_idx = rng.sample(range(len(rows)), n_late) if n_late else []
    for i in late_idx:
        ts = datetime.strptime(rows[i]["event_time"], "%Y-%m-%d %H:%M:%S")
        rows[i]["ingest_time"] = (ts + timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")

    # 4) duplicates: repeat whole rows verbatim (same event_id)
    n_dup = int(len(rows) * args.dup_rate)
    dups = [dict(rows[rng.randrange(len(rows))]) for _ in range(n_dup)]

    feed = rows + dups
    rng.shuffle(feed)          # arrival order is not event order

    for row in feed:
        row["event_date"] = row["event_time"][:10]
        row["amount_usd"] = round(float(row["amount"]) / float(row["fx_rate"]), 6)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "events.jsonl"
    with out.open("w", encoding="utf-8") as fh:
        for row in feed:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    unique_ids = {r["event_id"] for r in feed}
    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "seed": args.seed,
        "events_generated": len(rows),
        "duplicates_injected": len(dups),
        "late_injected": n_late,
        "out_of_order_swaps": n_ooo,
        "feed_lines": len(feed),
        "unique_event_ids": len(unique_ids),
        "hotspot": args.hotspot,
        "hotspot_share": round(
            sum(1 for r in feed if r["channel"] == args.hotspot) / max(1, len(feed)), 4
        ),
        "by_channel": {
            ch: sum(1 for r in feed if r["channel"] == ch)
            for ch in sorted({r["channel"] for r in feed})
        },
        "event_date_range": [
            min(r["event_date"] for r in feed),
            max(r["event_date"] for r in feed),
        ],
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=1))
    print(f"\nfeed -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
