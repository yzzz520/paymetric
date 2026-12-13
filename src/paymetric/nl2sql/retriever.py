"""Stage 1 · retrieval.

The job is narrow on purpose: given a question, return the metric candidates and
the dimensions it mentions, with a score and the reason for the score. It does
not write SQL and does not touch the database beyond reading column names for the
LLM context.

Why this stage exists at all: a schema-stuffed prompt has to decide *inside the
model* which of 24 tables and 200 columns matter. Retrieval makes that decision
outside the model, deterministically, and leaves a trace an engineer can audit —
which is also what makes the end-to-end evaluation meaningful (a wrong answer can
be attributed to retrieval or to planning).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import QUERYABLE_TABLES
from ..semantic.model import KNOWN_DIMENSIONS, MetricDef
from ..semantic.registry import MetricMatch, MetricRegistry


@dataclass
class RetrievalResult:
    question: str
    metric_matches: list[MetricMatch] = field(default_factory=list)
    dimensions: list[str] = field(default_factory=list)
    dim_evidence: list[tuple[str, str]] = field(default_factory=list)
    elapsed_ms: float = 0.0

    @property
    def top_metric(self) -> MetricDef | None:
        return self.metric_matches[0].metric if self.metric_matches else None

    @property
    def top_score(self) -> float:
        return self.metric_matches[0].score if self.metric_matches else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "candidates": [m.as_dict() for m in self.metric_matches],
            "dimensions": list(self.dimensions),
            "dim_evidence": [{"dimension": d, "keyword": k} for d, k in self.dim_evidence],
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


class Retriever:
    """Hybrid metric + dimension retrieval over the semantic registry."""

    def __init__(
        self,
        registry: MetricRegistry,
        threshold: float = 0.45,
        top_k: int = 3,
    ) -> None:
        self.registry = registry
        self.threshold = threshold
        self.top_k = top_k

    def retrieve(self, question: str) -> RetrievalResult:
        import time as _time

        t0 = _time.perf_counter()
        matches = self.registry.match(question, top_k=self.top_k, threshold=self.threshold)
        # Dimension slots are read from the question *minus the metric phrase*.
        # Otherwise "渠道成本率" would leak ``channel`` as a grouping dimension just
        # because the metric name contains the word 渠道.
        stripped = self.strip_metric_phrases(question, matches)
        dim_hits = self.registry.resolve_dimensions(stripped)
        dims = [d for d, _ in dim_hits if d in KNOWN_DIMENSIONS]
        return RetrievalResult(
            question=question,
            metric_matches=matches,
            dimensions=dims,
            dim_evidence=dim_hits,
            elapsed_ms=(_time.perf_counter() - t0) * 1000,
        )

    @staticmethod
    def strip_metric_phrases(question: str, matches: list[MetricMatch]) -> str:
        if not matches:
            return question
        top = matches[0]
        phrases = [
            top.metric.metric,
            top.metric.title,
            *top.metric.synonyms,
            top.matched_on,
        ]
        text = question
        lowered = text.lower()
        # longest first, so "支付成功率" is removed before "成功率" leaves a tail
        for phrase in sorted({p for p in phrases if p}, key=len, reverse=True):
            idx = lowered.find(phrase.lower())
            while idx >= 0:
                text = text[:idx] + " " * len(phrase) + text[idx + len(phrase):]
                lowered = text.lower()
                idx = lowered.find(phrase.lower())
        return text

    # -- LLM / baseline context -----------------------------------------
    @staticmethod
    def schema_digest(warehouse: Any, tables: tuple[str, ...] | list[str] | None = None) -> str:
        """Render physical columns for prompt stuffing (baseline path)."""
        names = list(tables or QUERYABLE_TABLES)
        lines: list[str] = []
        existing = warehouse.objects().get("table", []) + warehouse.objects().get("view", [])
        for name in names:
            if name not in existing:
                continue
            cols = warehouse.column_names(name)
            if not cols:
                continue
            lines.append(f"TABLE {name} ({', '.join(cols)});")
        return "\n".join(lines)

    def metric_digest(self) -> str:
        return self.registry.to_prompt_context()

    def context_for_llm(self, warehouse: Any) -> str:
        return (
            "SEMANTIC METRICS (prefer these; each is a compiled definition):\n"
            f"{self.metric_digest()}\n\n"
            "PHYSICAL SCHEMA:\n"
            f"{self.schema_digest(warehouse)}"
        )


def retrieve(question: str, registry: MetricRegistry) -> RetrievalResult:
    return Retriever(registry).retrieve(question)
