"""Fault injection.

Each defect is independently switchable and reports how many rows it touched, so
a downstream test can assert on a *count*, not on a vibe. The channel-success
drop is calibrated in absolute rate points: it flips exactly
``round(drop_points * n_matched)`` successful attempts, which makes the injected
delta measurable and the attribution test falsifiable.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field

INJECTED_DECLINE_REASON = "CHANNEL_DECLINE"


class ChannelDrop(BaseModel):
    """Degrade one (country, channel) pair inside a date window."""

    country: str
    channel: str
    start_date: str
    end_date: str
    drop_points: float = Field(default=0.20, gt=0.0, le=1.0)


class DefectConfig(BaseModel):
    channel_drop: ChannelDrop | None = None
    duplicate_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    out_of_order_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    dirty_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    late_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    late_hours: int = 6
    seed: int = 7

    def any_enabled(self) -> bool:
        return bool(
            self.channel_drop
            or self.duplicate_rate
            or self.out_of_order_rate
            or self.dirty_rate
            or self.late_rate
        )


@dataclass
class DefectReport:
    """What was actually done to the data — the ground truth for verification."""

    stats: dict[str, Any] = field(default_factory=dict)
    injected_combo: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"stats": dict(self.stats), "injected_combo": dict(self.injected_combo or {})}


def _rate(rows: list[dict[str, Any]]) -> float:
    if not rows:
        return 0.0
    return sum(1 for r in rows if r["status"] == "SUCCESS") / len(rows)


def apply_channel_drop(
    rows: list[dict[str, Any]], cfg: ChannelDrop, rng: random.Random
) -> tuple[int, dict[str, Any]]:
    matched = [
        r
        for r in rows
        if r["country"] == cfg.country
        and r["channel"] == cfg.channel
        and cfg.start_date <= r["event_time"][:10] <= cfg.end_date
    ]
    if not matched:
        return 0, {"matched": 0, "flipped": 0}
    before = _rate(matched)
    successes = [r for r in matched if r["status"] == "SUCCESS"]
    k = int(round(cfg.drop_points * len(matched)))
    k = min(k, len(successes))
    victims = rng.sample(successes, k) if k else []
    for r in victims:
        r["status"] = "FAILED"
        r["fail_reason"] = INJECTED_DECLINE_REASON
    return k, {
        "matched": len(matched),
        "flipped": k,
        "success_rate_before": round(before, 6),
        "success_rate_after": round(_rate(matched), 6),
        "target_drop_points": cfg.drop_points,
        "observed_drop_points": round(before - _rate(matched), 6),
    }


def apply_duplicates(
    rows: list[dict[str, Any]], rate: float, rng: random.Random
) -> tuple[list[dict[str, Any]], int]:
    if rate <= 0:
        return [], 0
    n = int(round(rate * len(rows)))
    dup_src = rng.sample(rows, min(n, len(rows)))
    dups: list[dict[str, Any]] = []
    for src in dup_src:
        d = dict(src)
        d["event_id"] = src["event_id"] + "_dup"
        # redelivery always shows up later, with identical business payload
        d["ingest_time"] = (
            datetime.strptime(src["ingest_time"], "%Y-%m-%d %H:%M:%S")
            + timedelta(seconds=rng.randrange(1, 90))
        ).strftime("%Y-%m-%d %H:%M:%S")
        dups.append(d)
    return dups, len(dups)


def apply_out_of_order(rows: list[dict[str, Any]], rate: float, rng: random.Random) -> int:
    """Shuffle emission order so arrival order disagrees with event_time."""
    if rate <= 0 or len(rows) < 4:
        return 0
    n = int(round(rate * len(rows)))
    idx = list(range(len(rows)))
    swapped = 0
    for _ in range(n):
        i = rng.randrange(len(idx))
        j = rng.randrange(len(idx))
        if i != j:
            idx[i], idx[j] = idx[j], idx[i]
            swapped += 1
    reordered = [rows[i] for i in idx]
    rows[:] = reordered
    return swapped


def apply_dirty(
    rows: list[dict[str, Any]], rate: float, rng: random.Random
) -> tuple[dict[str, int], int]:
    """Three dirty shapes, so the DWD validation rule has more than one branch."""
    counts = {"negative_amount": 0, "missing_country": 0, "invalid_currency": 0}
    if rate <= 0:
        return counts, 0
    n = int(round(rate * len(rows)))
    victims = rng.sample(rows, min(n, len(rows)))
    kinds = ("negative_amount", "missing_country", "invalid_currency")
    for i, r in enumerate(victims):
        kind = kinds[i % len(kinds)]
        counts[kind] += 1
        r["is_dirty"] = 1
        r["dirty_reason"] = kind
        if kind == "negative_amount":
            r["amount"] = -abs(float(r["amount"]))
        elif kind == "missing_country":
            r["country"] = None
        else:
            r["currency"] = "XXX"
    return counts, len(victims)


def apply_late(
    rows: list[dict[str, Any]], rate: float, hours: int, rng: random.Random
) -> int:
    if rate <= 0:
        return 0
    n = int(round(rate * len(rows)))
    victims = rng.sample(rows, min(n, len(rows)))
    for r in victims:
        r["ingest_time"] = (
            datetime.strptime(r["ingest_time"], "%Y-%m-%d %H:%M:%S") + timedelta(hours=hours)
        ).strftime("%Y-%m-%d %H:%M:%S")
    return len(victims)


def apply_all(
    rows: list[dict[str, Any]], cfg: DefectConfig | None = None
) -> tuple[list[dict[str, Any]], DefectReport]:
    """Mutate ``rows`` in place for in-place defects; return the full emission list."""
    cfg = cfg or DefectConfig()
    rng = random.Random(cfg.seed)
    report = DefectReport()
    stats: dict[str, Any] = {}

    if cfg.channel_drop:
        flipped, s = apply_channel_drop(rows, cfg.channel_drop, rng)
        stats["channel_drop"] = s
        report.injected_combo = {
            "country": cfg.channel_drop.country,
            "channel": cfg.channel_drop.channel,
            "start_date": cfg.channel_drop.start_date,
            "end_date": cfg.channel_drop.end_date,
            "flipped": flipped,
        }
    else:
        stats["channel_drop"] = {"matched": 0, "flipped": 0}

    dups, n_dups = apply_duplicates(rows, cfg.duplicate_rate, rng)
    stats["duplicate"] = {"injected": n_dups, "rate": cfg.duplicate_rate}

    swapped = apply_out_of_order(rows, cfg.out_of_order_rate, rng)
    stats["out_of_order"] = {"swaps": swapped, "rate": cfg.out_of_order_rate}

    dirty_counts, n_dirty = apply_dirty(rows, cfg.dirty_rate, rng)
    stats["dirty"] = {**dirty_counts, "total": n_dirty, "rate": cfg.dirty_rate}

    n_late = apply_late(rows, cfg.late_rate, cfg.late_hours, rng)
    stats["late"] = {"injected": n_late, "late_hours": cfg.late_hours, "rate": cfg.late_rate}

    report.stats = stats
    emission = rows + dups
    emission.sort(key=lambda r: r["ingest_time"])
    return emission, report
