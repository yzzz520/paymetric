"""Metric DSL model.

The DSL is the contract between the business definition and the SQL that runs.
Everything a reviewer would ask about a metric has a field here:

* ``definition`` — the sentence a business user signs off on;
* ``numerator`` / ``denominator`` — the executable form of that sentence;
* ``filters.exclude`` — the exclusions that caused last quarter's number fight;
* ``synonyms`` — what people actually type when they ask for it;
* ``grain`` — the dimensions this metric is *meaningful* at (asking for an
  unsupported dimension is a semantic error, not a SQL error);
* ``version`` + ``changelog`` — the audit trail of definition changes.

Cross-field validation is deliberate: a metric whose ``version`` disagrees with
the last changelog entry is rejected at load time, so the registry can never hold
a metric whose history does not explain its current definition.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..config import QUERYABLE_TABLES

MetricKind = Literal["ratio", "scalar", "percentile"]
MetricUnit = Literal["ratio", "ms", "usd", "count"]

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")

#: Dimensions that exist in the semantic layer and may appear in ``grain``.
KNOWN_DIMENSIONS: tuple[str, ...] = (
    "country",
    "region",
    "risk_level",
    "channel",
    "channel_type",
    "card_scheme",
    "amount_bucket",
    "merchant_id",
    "industry",
    "currency",
)

#: Time grains the compiler knows how to bucket. ``None`` means no bucketing.
TIME_GRAINS: tuple[str, ...] = ("day", "week", "month")


class ChangelogEntry(BaseModel):
    version: int = Field(ge=1)
    date: str
    note: str


class MetricFilters(BaseModel):
    """Exclusions applied to every compilation of this metric."""

    exclude: list[str] = Field(default_factory=list)

    def as_sql(self) -> str:
        if not self.exclude:
            return ""
        clauses = [f"NOT ({expr})" for expr in self.exclude]
        return " AND " + " AND ".join(clauses)


class PercentileSpec(BaseModel):
    column: str
    p: float = Field(gt=0.0, lt=1.0)

    @property
    def rank_pct(self) -> int:
        return int(round(self.p * 100))


class MetricDef(BaseModel):
    metric: str
    title: str
    domain: str
    definition: str
    synonyms: list[str] = Field(default_factory=list)
    grain: list[str]
    source: str = "v_sem_payment"
    time_column: str = "event_date"
    filters: MetricFilters = Field(default_factory=MetricFilters)

    kind: MetricKind = "ratio"
    numerator: str | None = None
    denominator: str | None = None
    percentile: PercentileSpec | None = None

    unit: MetricUnit = "ratio"
    value_format: str = "0.0000"
    owner: str
    version: int = Field(ge=1)
    changelog: list[ChangelogEntry] = Field(default_factory=list)

    # ---- validation ---------------------------------------------------
    @field_validator("metric")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError(f"metric name must match {_NAME_RE.pattern}: {v!r}")
        return v

    @field_validator("grain")
    @classmethod
    def _check_grain(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("grain must list at least one dimension")
        unknown = [d for d in v if d not in KNOWN_DIMENSIONS]
        if unknown:
            raise ValueError(f"unknown dimensions in grain: {unknown}")
        if len(set(v)) != len(v):
            raise ValueError("duplicate dimension in grain")
        return v

    @field_validator("source")
    @classmethod
    def _check_source(cls, v: str) -> str:
        if v not in QUERYABLE_TABLES:
            raise ValueError(f"source not in queryable tables: {v!r}")
        return v

    @model_validator(mode="after")
    def _check_shape(self) -> "MetricDef":
        if self.kind in ("ratio", "scalar"):
            if not self.numerator:
                raise ValueError(f"{self.metric}: numerator is required for kind={self.kind}")
            if self.kind == "ratio" and not self.denominator:
                raise ValueError(f"{self.metric}: denominator is required for kind=ratio")
        if self.kind == "percentile" and not self.percentile:
            raise ValueError(f"{self.metric}: kind=percentile requires a percentile spec")
        if self.changelog:
            last = self.changelog[-1].version
            if last != self.version:
                raise ValueError(
                    f"{self.metric}: version={self.version} but last changelog entry is v{last}"
                )
            versions = [c.version for c in self.changelog]
            if versions != sorted(versions) or len(set(versions)) != len(versions):
                raise ValueError(f"{self.metric}: changelog versions must be ascending and unique")
        else:
            raise ValueError(f"{self.metric}: changelog is required (口径 must be auditable)")
        return self

    # ---- derived ------------------------------------------------------
    @property
    def dims(self) -> list[str]:
        return list(self.grain)

    def supports(self, dims: list[str]) -> tuple[bool, list[str]]:
        illegal = [d for d in dims if d not in self.grain]
        return (not illegal), illegal

    def search_text(self) -> list[str]:
        return [self.metric, self.title, self.definition, *self.synonyms]

    def changelog_text(self) -> str:
        return "\n".join(f"v{c.version} {c.date} {c.note}" for c in self.changelog)
