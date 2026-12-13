"""Insight layer: metric anomaly attribution."""

from .attribution import (
    AttributionResult,
    Contribution,
    attribute,
    scan_dimension_sets,
    verify_injection,
)

__all__ = [
    "AttributionResult",
    "Contribution",
    "attribute",
    "scan_dimension_sets",
    "verify_injection",
]
