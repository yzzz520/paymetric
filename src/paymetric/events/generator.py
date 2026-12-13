"""Synthetic cross-border acquiring event generator.

Design constraints that make the data usable for *falsifiable* testing later:

* every attempt has a stable ``attempt_id`` so redelivery produces duplicates
  rather than new business;
* success probability is a per-(country, channel, card_scheme) baseline, so a
  defect injected on one combination is a real, localisable signal;
* ``fx_rate`` follows a per-currency daily random walk, so any revenue figure in
  USD is only correct if the pipeline carries the rate the event settled at;
* amounts are log-normal (long tail) so percentile/bucket logic has something to
  chew on;
* auxiliary feeds (refund / chargeback / reconciliation) are derived from the
  payment attempts, never invented independently.
"""

from __future__ import annotations

import math
import random
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable

# --------------------------------------------------------------------------
# Reference data. Single source of truth: the warehouse seeds are loaded from
# these tables, so a merchant that appears in events always exists in dim.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CountrySpec:
    code: str
    name: str
    region: str
    currency: str
    base_success: float
    local_per_usd: float
    risk_level: str


COUNTRIES: tuple[CountrySpec, ...] = (
    CountrySpec("US", "United States", "NA", "USD", 0.920, 1.0, "low"),
    CountrySpec("DE", "Germany", "EU", "EUR", 0.900, 0.920, "low"),
    CountrySpec("JP", "Japan", "APAC", "JPY", 0.930, 150.0, "low"),
    CountrySpec("SG", "Singapore", "APAC", "SGD", 0.910, 1.340, "low"),
    CountrySpec("BR", "Brazil", "LATAM", "BRL", 0.780, 5.050, "medium"),
    CountrySpec("IN", "India", "APAC", "INR", 0.740, 83.0, "high"),
    CountrySpec("ID", "Indonesia", "APAC", "IDR", 0.760, 15600.0, "medium"),
    CountrySpec("MX", "Mexico", "LATAM", "MXN", 0.800, 17.20, "medium"),
)

COUNTRY_BY_CODE = {c.code: c for c in COUNTRIES}

#: Traffic share per country (sums to 1.0).
COUNTRY_WEIGHTS: dict[str, float] = {
    "US": 0.24, "DE": 0.16, "JP": 0.14, "SG": 0.12,
    "BR": 0.11, "IN": 0.10, "ID": 0.08, "MX": 0.05,
}


@dataclass(frozen=True)
class ChannelSpec:
    channel: str
    name: str
    channel_type: str
    cost_rate: float
    settlement_lag_days: int
    success_delta: float
    schemes: tuple[tuple[str, float], ...]
    weight: float


CHANNELS: tuple[ChannelSpec, ...] = (
    ChannelSpec(
        "card", "Card acquiring", "card", 0.029, 2, 0.0,
        (("VISA", 0.45), ("MASTERCARD", 0.40), ("AMEX", 0.08), ("UNIONPAY", 0.07)),
        0.62,
    ),
    ChannelSpec(
        "local_wallet", "Local wallet", "wallet", 0.019, 1, 0.025,
        (("WALLET", 1.0),),
        0.26,
    ),
    ChannelSpec(
        "bank_transfer", "Bank transfer", "bank", 0.011, 3, -0.050,
        (("BANK", 1.0),),
        0.12,
    ),
)

CHANNEL_BY_NAME = {c.channel: c for c in CHANNELS}

#: fee the merchant pays us, as a share of settled volume
MERCHANTS: tuple[dict[str, Any], ...] = (
    {"merchant_id": "M1001", "merchant_name": "Aurora Digital", "industry": "digital_goods", "is_internal": 0, "take_rate": 0.0220, "country": "US"},
    {"merchant_id": "M1002", "merchant_name": "Nordwind Outdoors", "industry": "retail", "is_internal": 0, "take_rate": 0.0185, "country": "DE"},
    {"merchant_id": "M1003", "merchant_name": "Sakura Travel", "industry": "travel", "is_internal": 0, "take_rate": 0.0260, "country": "JP"},
    {"merchant_id": "M1004", "merchant_name": "Merlion Market", "industry": "marketplace", "is_internal": 0, "take_rate": 0.0200, "country": "SG"},
    {"merchant_id": "M1005", "merchant_name": "Carnaval Store", "industry": "retail", "is_internal": 0, "take_rate": 0.0310, "country": "BR"},
    {"merchant_id": "M1006", "merchant_name": "Indus Bazaar", "industry": "marketplace", "is_internal": 0, "take_rate": 0.0330, "country": "IN"},
    {"merchant_id": "M1007", "merchant_name": "Nusantara Pay", "industry": "digital_goods", "is_internal": 0, "take_rate": 0.0290, "country": "ID"},
    {"merchant_id": "M1008", "merchant_name": "Azteca Games", "industry": "gaming", "is_internal": 0, "take_rate": 0.0340, "country": "MX"},
    {"merchant_id": "M1009", "merchant_name": "Helios SaaS", "industry": "saas", "is_internal": 0, "take_rate": 0.0165, "country": "US"},
    {"merchant_id": "M1010", "merchant_name": "Baltic Foods", "industry": "grocery", "is_internal": 0, "take_rate": 0.0150, "country": "DE"},
    # internal / test merchants — the semantic layer explicitly excludes these
    {"merchant_id": "M9001", "merchant_name": "Internal QA Sandbox", "industry": "internal", "is_internal": 1, "take_rate": 0.0, "country": "SG"},
    {"merchant_id": "M9002", "merchant_name": "Internal Load Test", "industry": "internal", "is_internal": 1, "take_rate": 0.0, "country": "US"},
)

MERCHANT_WEIGHTS: dict[str, float] = {
    "M1001": 0.15, "M1002": 0.13, "M1003": 0.11, "M1004": 0.10,
    "M1005": 0.09, "M1006": 0.08, "M1007": 0.07, "M1008": 0.06,
    "M1009": 0.08, "M1010": 0.05, "M9001": 0.05, "M9002": 0.03,
}

FAIL_REASONS: tuple[tuple[str, float], ...] = (
    ("AUTH_DECLINED", 0.30),
    ("INSUFFICIENT_FUNDS", 0.18),
    ("DO_NOT_HONOR", 0.14),
    ("3DS_FAILED", 0.10),
    ("RISK_REJECT", 0.10),
    ("CHANNEL_TIMEOUT", 0.10),
    ("INVALID_CARD", 0.08),
)

#: Reasons that belong to the issuer/authentication step rather than to the
#: merchant. ``auth_pass_rate`` is defined on this set.
AUTH_REASONS: tuple[str, ...] = ("AUTH_DECLINED", "DO_NOT_HONOR", "3DS_FAILED")

#: Relative hourly traffic weight (local time), used for diurnal seasonality.
HOUR_WEIGHTS: tuple[float, ...] = (
    0.35, 0.28, 0.22, 0.20, 0.22, 0.30, 0.45, 0.62,
    0.78, 0.90, 1.00, 1.05, 1.02, 0.98, 1.00, 1.06,
    1.10, 1.14, 1.16, 1.08, 0.92, 0.75, 0.58, 0.44,
)


def _weighted(rng: random.Random, pairs: Iterable[tuple[Any, float]]) -> Any:
    items = list(pairs)
    total = sum(w for _, w in items)
    r = rng.random() * total
    upto = 0.0
    for value, w in items:
        upto += w
        if r <= upto:
            return value
    return items[-1][0]


@dataclass
class Dataset:
    """Everything one generation run produced, ready for the loader."""

    payments: list[dict[str, Any]] = field(default_factory=list)
    refunds: list[dict[str, Any]] = field(default_factory=list)
    chargebacks: list[dict[str, Any]] = field(default_factory=list)
    recon: list[dict[str, Any]] = field(default_factory=list)
    seeded_merchants: list[dict[str, Any]] = field(default_factory=list)
    seeded_channels: list[dict[str, Any]] = field(default_factory=list)
    seeded_countries: list[dict[str, Any]] = field(default_factory=list)
    defect_stats: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    start_date: str = ""
    end_date: str = ""

    @property
    def n_payments(self) -> int:
        return len(self.payments)


@dataclass
class GeneratorConfig:
    n_attempts: int = 20_000
    days: int = 14
    end_date: date = date(2026, 12, 11)
    seed: int = 20261211
    pending_rate: float = 0.015
    refund_rate: float = 0.025
    chargeback_rate: float = 0.004
    recon_diff_rate: float = 0.012
    amount_median_usd: float = 48.0
    amount_sigma: float = 1.05
    fx_daily_vol: float = 0.006
    allowed_lateness_min: int = 120


class PaymentEventGenerator:
    """Deterministic given ``seed``; reproducible across machines."""

    def __init__(self, config: GeneratorConfig | None = None) -> None:
        self.cfg = config or GeneratorConfig()
        self.rng = random.Random(self.cfg.seed)
        self._fx_path = self._build_fx_path()

    # -- FX -------------------------------------------------------------
    def _dates(self) -> list[date]:
        end = self.cfg.end_date
        return [end - timedelta(days=self.cfg.days - 1 - i) for i in range(self.cfg.days)]

    def _build_fx_path(self) -> dict[tuple[str, str], float]:
        """Per (currency, date) rate: local units per 1 USD, random walk."""
        out: dict[tuple[str, str], float] = {}
        dates = self._dates()
        for spec in COUNTRIES:
            base = spec.local_per_usd
            rate = base
            for d in dates:
                drift = self.rng.gauss(0.0, self.cfg.fx_daily_vol)
                # mean-reverting so 14 days never wander far from base
                rate = rate * (1.0 + drift) + (base - rate) * 0.15
                out[(spec.currency, d.isoformat())] = round(rate, 6)
        return out

    def fx_rate(self, currency: str, day: str) -> float:
        return self._fx_path.get((currency, day), 1.0)

    # -- amounts --------------------------------------------------------
    def _amount_usd(self, country: CountrySpec) -> float:
        mu = math.log(self.cfg.amount_median_usd)
        # higher-risk markets skew to smaller tickets
        scale = 0.62 if country.risk_level == "high" else 0.85 if country.risk_level == "medium" else 1.0
        v = self.rng.lognormvariate(mu, self.cfg.amount_sigma) * scale
        return round(min(max(v, 1.0), 25_000.0), 2)

    def _latency_ms(self, channel: ChannelSpec, status: str) -> int:
        base = {"card": 820.0, "local_wallet": 640.0, "bank_transfer": 2400.0}[channel.channel]
        if status != "SUCCESS":
            base *= 0.82  # declines typically fail fast
        v = self.rng.lognormvariate(math.log(base), 0.62)
        return int(min(max(v, 25), 30_000))

    # -- core -----------------------------------------------------------
    def _hour_pick(self) -> int:
        pairs = [(h, HOUR_WEIGHTS[h]) for h in range(24)]
        return int(_weighted(self.rng, pairs))

    def generate_payments(self) -> list[dict[str, Any]]:
        cfg = self.cfg
        dates = self._dates()
        day_pairs = [(d, 1.0 + 0.04 * math.sin(i / 2.0)) for i, d in enumerate(dates)]
        merchant_pairs = list(MERCHANT_WEIGHTS.items())
        country_pairs = list(COUNTRY_WEIGHTS.items())
        channel_pairs = [(c.channel, c.weight) for c in CHANNELS]
        rows: list[dict[str, Any]] = []

        for i in range(cfg.n_attempts):
            day = _weighted(self.rng, day_pairs)
            day_s = day.isoformat()
            hour = self._hour_pick()
            minute = self.rng.randrange(60)
            second = self.rng.randrange(60)
            event_dt = datetime(day.year, day.month, day.day, hour, minute, second)

            country = COUNTRY_BY_CODE[_weighted(self.rng, country_pairs)]
            channel = CHANNEL_BY_NAME[_weighted(self.rng, channel_pairs)]
            merchant_id = _weighted(self.rng, merchant_pairs)
            scheme = _weighted(self.rng, channel.schemes)

            attempt_id = f"att_{day_s.replace('-', '')}_{i:08d}"
            event_id = f"evt_{uuid.UUID(int=self.rng.getrandbits(128)).hex[:26]}"

            amount_usd = self._amount_usd(country)
            fx = self.fx_rate(country.currency, day_s)
            amount_local = round(amount_usd * fx, 2)

            p_success = country.base_success + channel.success_delta
            # card scheme friction: AMEX/UNIONPAY lose a few points of approval
            if scheme == "AMEX":
                p_success -= 0.02
            elif scheme == "UNIONPAY":
                p_success -= 0.05
            p_success = min(max(p_success, 0.35), 0.985)

            roll = self.rng.random()
            if roll < cfg.pending_rate:
                status, fail_reason = "PENDING", None
            elif roll < cfg.pending_rate + (1 - cfg.pending_rate) * p_success:
                status, fail_reason = "SUCCESS", None
            else:
                status = "FAILED"
                fail_reason = _weighted(self.rng, FAIL_REASONS)

            latency = self._latency_ms(channel, status)
            # a slice of traffic arrives late — flagged downstream, not dropped
            lag_min = 0 if self.rng.random() > 0.05 else int(
                self.rng.expovariate(1 / 55.0) + cfg.allowed_lateness_min + 1
            )
            ingest_dt = event_dt + timedelta(minutes=lag_min, seconds=2)

            rows.append(
                {
                    "event_id": event_id,
                    "attempt_id": attempt_id,
                    "merchant_id": merchant_id,
                    "country": country.code,
                    "currency": country.currency,
                    "channel": channel.channel,
                    "card_scheme": scheme,
                    "amount": amount_local,
                    "fx_rate": fx,
                    "status": status,
                    "fail_reason": fail_reason,
                    "latency_ms": latency,
                    "event_time": event_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "ingest_time": ingest_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "is_dirty": 0,
                    "dirty_reason": None,
                }
            )

        rows.sort(key=lambda r: r["event_time"])
        return rows

    # -- derived feeds --------------------------------------------------
    def generate_refunds(self, payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in payments:
            if p["status"] != "SUCCESS":
                continue
            p_ref = self.cfg.refund_rate * (1.6 if p["channel"] == "local_wallet" else 1.0)
            if self.rng.random() < p_ref:
                ts = datetime.strptime(p["event_time"], "%Y-%m-%d %H:%M:%S") + timedelta(
                    hours=self.rng.randrange(1, 240)
                )
                out.append(
                    {
                        "refund_id": f"rfd_{uuid.UUID(int=self.rng.getrandbits(128)).hex[:24]}",
                        "attempt_id": p["attempt_id"],
                        "refund_amount": round(p["amount"] * self.rng.choice((1.0, 1.0, 0.5)), 2),
                        "currency": p["currency"],
                        "refund_reason": self.rng.choice(
                            ("customer_request", "duplicate_charge", "product_return", "fraud")
                        ),
                        "event_time": ts.strftime("%Y-%m-%d %H:%M:%S"),
                        "ingest_time": (ts + timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                )
        return out

    def generate_chargebacks(self, payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in payments:
            if p["status"] != "SUCCESS" or p["channel"] != "card":
                continue
            if self.rng.random() < self.cfg.chargeback_rate:
                ts = datetime.strptime(p["event_time"], "%Y-%m-%d %H:%M:%S") + timedelta(
                    days=self.rng.randrange(2, 20)
                )
                out.append(
                    {
                        "chargeback_id": f"cbk_{uuid.UUID(int=self.rng.getrandbits(128)).hex[:24]}",
                        "attempt_id": p["attempt_id"],
                        "amount": p["amount"],
                        "reason_code": self.rng.choice(
                            ("4855", "4863", "4870", "13.1", "13.3")
                        ),
                        "event_time": ts.strftime("%Y-%m-%d %H:%M:%S"),
                        "ingest_time": (ts + timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                )
        return out

    def generate_recon(self, payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Channel settlement file vs our ledger. Mismatch = amount or FX drift."""
        out: list[dict[str, Any]] = []
        for p in payments:
            if p["status"] == "PENDING":
                continue
            if self.rng.random() >= self.cfg.recon_diff_rate:
                continue
            settle_day = (
                datetime.strptime(p["event_time"], "%Y-%m-%d %H:%M:%S")
                + timedelta(days=CHANNEL_BY_NAME[p["channel"]].settlement_lag_days)
            ).date()
            drift = self.rng.uniform(0.0005, 0.02)
            out.append(
                {
                    "recon_id": f"rcn_{uuid.UUID(int=self.rng.getrandbits(128)).hex[:24]}",
                    "attempt_id": p["attempt_id"],
                    "channel_amount": round(p["amount"] * (1 - drift), 2),
                    "internal_amount": p["amount"],
                    "settle_date": settle_day.isoformat(),
                    "ingest_time": settle_day.strftime("%Y-%m-%d") + " 06:00:00",
                }
            )
        return out

    # -- seeds ----------------------------------------------------------
    def seed_dimensions(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        start = (self.cfg.end_date - timedelta(days=self.cfg.days + 76)).isoformat()
        change_day = (self.cfg.end_date - timedelta(days=self.cfg.days // 2)).isoformat()

        merchants: list[dict[str, Any]] = []
        for m in MERCHANTS:
            merchants.append(
                {
                    "snapshot_id": f"{m['merchant_id']}@{start}",
                    "merchant_id": m["merchant_id"],
                    "merchant_name": m["merchant_name"],
                    "industry": m["industry"],
                    "is_internal": m["is_internal"],
                    "take_rate": m["take_rate"],
                    "country": m["country"],
                    "effective_date": start,
                }
            )
        # two real SCD2 changes: a renegotiated take rate, and a merchant that
        # was promoted out of the internal bucket mid-window.
        merchants.append(
            {
                "snapshot_id": f"M1003@{change_day}",
                "merchant_id": "M1003",
                "merchant_name": "Sakura Travel",
                "industry": "travel",
                "is_internal": 0,
                "take_rate": 0.0235,
                "country": "JP",
                "effective_date": change_day,
            }
        )
        merchants.append(
            {
                "snapshot_id": f"M9002@{change_day}",
                "merchant_id": "M9002",
                "merchant_name": "Internal Load Test (migrated)",
                "industry": "internal",
                "is_internal": 0,
                "take_rate": 0.0120,
                "country": "US",
                "effective_date": change_day,
            }
        )

        channels: list[dict[str, Any]] = []
        for c in CHANNELS:
            channels.append(
                {
                    "snapshot_id": f"{c.channel}@{start}",
                    "channel": c.channel,
                    "channel_name": c.name,
                    "channel_type": c.channel_type,
                    "cost_rate": c.cost_rate,
                    "settlement_lag_days": c.settlement_lag_days,
                    "effective_date": start,
                }
            )
        channels.append(
            {
                "snapshot_id": f"local_wallet@{change_day}",
                "channel": "local_wallet",
                "channel_name": "Local wallet",
                "channel_type": "wallet",
                "cost_rate": 0.0175,
                "settlement_lag_days": 1,
                "effective_date": change_day,
            }
        )

        countries = [
            {
                "country": c.code,
                "country_name": c.name,
                "region": c.region,
                "risk_level": c.risk_level,
                "currency": c.currency,
            }
            for c in COUNTRIES
        ]
        return merchants, channels, countries

    # -- entry ----------------------------------------------------------
    def generate(self, payments: list[dict[str, Any]] | None = None) -> Dataset:
        import time as _time

        t0 = _time.perf_counter()
        if payments is None:
            payments = self.generate_payments()
        ds = Dataset()
        ds.payments = payments
        ds.refunds = self.generate_refunds(payments)
        ds.chargebacks = self.generate_chargebacks(payments)
        ds.recon = self.generate_recon(payments)
        ds.seeded_merchants, ds.seeded_channels, ds.seeded_countries = self.seed_dimensions()
        ds.start_date = self._dates()[0].isoformat()
        ds.end_date = self.cfg.end_date.isoformat()
        ds.elapsed_ms = (_time.perf_counter() - t0) * 1000
        return ds


def merge_defect_payments(base: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = base + extra
    out.sort(key=lambda r: r["ingest_time"])
    return out
