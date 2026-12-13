"""Metric semantic layer: DSL model, compiler, registry."""

from .compiler import (
    CompiledQuery,
    MetricCompiler,
    MetricComponents,
    TimeWindow,
    bucket_expr,
)
from .model import (
    KNOWN_DIMENSIONS,
    TIME_GRAINS,
    ChangelogEntry,
    MetricDef,
    MetricFilters,
    PercentileSpec,
)
from .registry import (
    DIM_KEYWORDS,
    MetricMatch,
    MetricRegistry,
    RegistryIssue,
    load_registry,
    merge_metrics,
    normalize,
)

__all__ = [
    "CompiledQuery",
    "ChangelogEntry",
    "DIM_KEYWORDS",
    "KNOWN_DIMENSIONS",
    "MetricCompiler",
    "MetricComponents",
    "MetricDef",
    "MetricFilters",
    "MetricMatch",
    "MetricRegistry",
    "PercentileSpec",
    "RegistryIssue",
    "TIME_GRAINS",
    "TimeWindow",
    "bucket_expr",
    "load_registry",
    "merge_metrics",
    "normalize",
]
