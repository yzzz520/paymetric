"""Payment event simulation package."""

from __future__ import annotations

from typing import Any

from .defects import DefectConfig, DefectReport, apply_all
from .generator import (
    CHANNELS,
    COUNTRIES,
    MERCHANTS,
    Dataset,
    GeneratorConfig,
    PaymentEventGenerator,
)

__all__ = [
    "CHANNELS",
    "COUNTRIES",
    "MERCHANTS",
    "Dataset",
    "DefectConfig",
    "DefectReport",
    "GeneratorConfig",
    "PaymentEventGenerator",
    "apply_all",
    "build_dataset",
    "load_dataset",
]


def build_dataset(
    n_attempts: int = 20_000,
    days: int = 14,
    seed: int = 20261211,
    defects: DefectConfig | None = None,
    end_date: Any = None,
) -> tuple[Dataset, DefectReport]:
    """Generate payments, inject defects, then derive the auxiliary feeds.

    Ordering matters: refunds/chargebacks/recon are derived from the *post-
    defect* attempt stream, so a channel that was degraded produces fewer
    refunds and the numbers stay internally consistent.
    """
    cfg = GeneratorConfig(n_attempts=n_attempts, days=days, seed=seed)
    if end_date is not None:
        cfg.end_date = end_date
    gen = PaymentEventGenerator(cfg)
    payments = gen.generate_payments()
    emission, report = apply_all(payments, defects or DefectConfig())
    ds = gen.generate(payments=emission)
    ds.defect_stats = report.as_dict()
    return ds, report


def load_dataset(warehouse: Any, ds: Dataset) -> dict[str, int]:
    """Bulk-load a Dataset into the ODS + seed tables. Returns inserted counts."""
    counts: dict[str, int] = {}
    counts["seed_merchant"] = warehouse.load("seed_merchant", ds.seeded_merchants)
    counts["seed_channel"] = warehouse.load("seed_channel", ds.seeded_channels)
    counts["seed_country"] = warehouse.load("seed_country", ds.seeded_countries)
    counts["ods_payment_event"] = warehouse.load("ods_payment_event", ds.payments)
    counts["ods_refund"] = warehouse.load("ods_refund", ds.refunds)
    counts["ods_chargeback"] = warehouse.load("ods_chargeback", ds.chargebacks)
    counts["ods_recon"] = warehouse.load("ods_recon", ds.recon)
    return counts
