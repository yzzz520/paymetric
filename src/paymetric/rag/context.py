"""Grounded retrieval: turn knowledge chunks into prompt context plus value filters.

Two distinct contributions, and they are worth separating because they fail
differently:

1. **Prose context** — the top-k chunk texts are injected into the LLM prompt (and
   kept in the response for citation). This is what makes the fallback path know
   that "Pix" is a local wallet and that ADS marts exclude nothing.
2. **Value filters** — market vocabulary ("Pix", "UPI", "小额") names a *column
   value*, not a column. A schema-only model cannot produce
   `country = 'BR' AND channel = 'local_wallet'` from DDL alone, and the template
   path has no value-slot mechanism at all. The bridge maps vocabulary to
   predicates, and only when the retrieved text actually supports the mapping.

The bridge is intentionally conservative: an alias must (a) appear in the question
and (b) be corroborated by the retrieved chunk text, otherwise no filter is emitted.
Wrong filters are worse than no filters — they silently answer a different question.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from ..knowledge.retriever import Hit, KnowledgeRetriever, RetrievalResult
from .derive import derive_filters

#: (column, value, how the corpus refers to it). Curated from glossary.md and the
#: two market notes — see docs/knowledge-base.md §4 for how this is maintained.
VOCABULARY: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("country", "BR", ("巴西", "brazil")),
    ("country", "IN", ("印度", "india")),
    ("country", "SG", ("新加坡", "singapore")),
    ("country", "ID", ("印尼", "印度尼西亚", "indonesia")),
    ("country", "MX", ("墨西哥", "mexico")),
    ("country", "JP", ("日本", "japan")),
    ("country", "DE", ("德国", "germany")),
    ("country", "US", ("美国", "united states")),
    ("channel", "local_wallet", ("本地钱包", "钱包", "pix", "upi", "wallet")),
    ("channel", "card", ("信用卡", "卡渠道", "credit card", "分期")),
    ("channel", "bank_transfer", ("银行转账", "转账", "bank transfer")),
    ("amount_bucket", "<10", ("小额", "小于10", "10美元以下")),
    ("amount_bucket", ">=1000", ("大额", "千元以上", "1000美元以上")),
    ("fail_reason", "3DS_FAILED", ("3ds", "3ds_failed", "挑战未完成")),
    ("card_scheme", "AMEX", ("amex", "美国运通")),
    ("card_scheme", "UNIONPAY", ("unionpay", "银联")),
)


@dataclass
class RagContext:
    query: str
    hits: list[Hit] = field(default_factory=list)
    filters: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    backend: str = ""
    method: str = "hybrid"
    degraded: bool = False
    degraded_reason: str = ""
    latency_ms: float = 0.0

    @property
    def refs(self) -> list[str]:
        return [h.chunk.ref for h in self.hits]

    def prompt_block(self, max_chars: int = 1200) -> str:
        """Compact grounding block for the LLM prompt (citations included)."""
        if not self.hits:
            return ""
        parts: list[str] = []
        used = 0
        for hit in self.hits:
            body = hit.chunk.text.strip()
            header = f"[{hit.chunk.ref}]"
            piece = f"{header}\n{body}"
            if used + len(piece) > max_chars:
                break
            parts.append(piece)
            used += len(piece)
        block = "\n\n".join(parts)
        if self.filters:
            block += "\n\nApply these filters (from the knowledge base): " + " AND ".join(self.filters)
        return block

    def as_dict(self, with_text: bool = False) -> dict[str, Any]:
        return {
            "query": self.query,
            "method": self.method,
            "backend": self.backend,
            "latency_ms": round(self.latency_ms, 3),
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "filters": list(self.filters),
            "notes": list(self.notes),
            "refs": self.refs,
            "hits": [
                {
                    "ref": h.chunk.ref,
                    "chunk_id": h.chunk.id,
                    "score": round(h.score, 6),
                    "rank": h.rank,
                    **({"text": h.chunk.text} if with_text else {}),
                }
                for h in self.hits
            ],
        }


class RagGrounder:
    """Retrieve → (optional) value filters → prompt block.

    ``vocab_source`` selects how the value mapping is obtained:

    * ``kb`` (default) — retrieve first, then map vocabulary **corroborated by the
      knowledge base**. Prose context is also returned.
    * ``static`` — **control arm**: the same :data:`VOCABULARY` table applied by
      alias match only. No retrieval, no corpus check, no prose context.

    The control exists to answer "does retrieval contribute anything, or is a
    hard-coded dictionary enough?". Its result is reported in
    `docs/benchmark.md §5.7`, whatever it shows.
    """

    def __init__(
        self,
        retriever: KnowledgeRetriever | None,
        top_k: int = 3,
        method: str = "hybrid",
        vocab_source: str = "kb",
    ) -> None:
        self.retriever = retriever
        self.top_k = top_k
        self.method = method
        self.vocab_source = vocab_source
        self._corpus_text: str | None = None

    def corpus_text(self) -> str:
        """Whole indexed corpus, used to corroborate a vocabulary mapping.

        Corroboration must not depend on which three chunks happened to win this
        query: the bridge is a view over the *knowledge base*, not over one
        retrieval result. Keeping it corpus-wide means "新加坡 → SG" is accepted
        because the glossary documents it, regardless of what ranks today.
        """
        if self._corpus_text is None:
            chunks = self.retriever.chunks if self.retriever else []
            self._corpus_text = " ".join(c.text.lower() for c in chunks)
        return self._corpus_text

    def ground(self, question: str) -> RagContext:
        if self.vocab_source == "static":
            return self._ground_static(question)
        return self._ground_kb(question)

    # -- control arm ------------------------------------------------------
    def _ground_static(self, question: str) -> RagContext:
        filters = alias_only_filters(question)
        return RagContext(
            query=question,
            hits=[],
            filters=filters,
            notes=["静态字典（无检索）"],
            backend="static",
            method="static",
            degraded=False,
            degraded_reason="control arm: vocabulary applied without retrieval",
            latency_ms=0.0,
        )

    # -- retrieval-backed -------------------------------------------------
    def _ground_kb(self, question: str) -> RagContext:
        assert self.retriever is not None, "kb vocabulary source needs a retriever"
        result: RetrievalResult = self.retriever.search(question, k=self.top_k, method=self.method)
        filters = extract_filters(question, result.hits, corpus_text=self.corpus_text())
        # gap-filling: only for columns the curated table left empty, so a known
        # mapping is never overridden (see rag/derive.py for the gates)
        known = {f.split(" = ")[0] for f in filters}
        derived = derive_filters(
            question, result.hits, existing_columns=known,
            extra_blocklist=[a for _, _, aliases in VOCABULARY for a in aliases],
        )
        if derived:
            filters = filters + derived
        notes: list[str] = []
        for hit in result.hits:
            path = hit.chunk.path
            if path.startswith("metric_"):
                notes.append(f"口径说明命中：{hit.chunk.ref}")
            elif path.startswith("incident_"):
                notes.append(f"历史事故参考：{hit.chunk.ref}")
            elif path.startswith("faq_"):
                notes.append(f"口径差异 FAQ：{hit.chunk.ref}")
        return RagContext(
            query=question,
            hits=result.hits,
            filters=filters,
            notes=notes,
            backend=result.backend,
            method=result.method,
            degraded=result.degraded,
            degraded_reason=result.degraded_reason,
            latency_ms=result.latency_ms,
        )


def alias_only_filters(question: str) -> list[str]:
    """Control path: map vocabulary by alias match alone, no retrieval, no check."""
    q = question.lower()
    filters: list[str] = []
    for column, value, aliases in VOCABULARY:
        if not any(a in q for a in aliases):
            continue
        predicate = f"{column} = '{value}'"
        if predicate not in filters:
            filters.append(predicate)
    return filters


def extract_filters(question: str, hits: Sequence[Hit], corpus_text: str | None = None) -> list[str]:
    """Map market vocabulary to SQL predicates, corroborated by the knowledge base.

    A mapping is emitted only when (a) an alias appears in the question and (b) the
    knowledge base documents the value or the alias. Wrong filters are worse than
    no filters — they answer a different question without saying so.
    """
    q = question.lower()
    corpus = corpus_text if corpus_text is not None else " ".join(h.text.lower() for h in hits)
    filters: list[str] = []
    for column, value, aliases in VOCABULARY:
        if not any(a in q for a in aliases):
            continue
        needle = value.lower()
        if needle not in corpus and not any(a in corpus for a in aliases):
            continue
        predicate = f"{column} = '{value}'"
        if predicate not in filters:
            filters.append(predicate)
    return filters


def build_grounder(
    warehouse: Any,
    top_k: int = 3,
    backend: str | None = None,
    method: str = "hybrid",
    vocab_source: str = "kb",
) -> RagGrounder:
    from ..knowledge.retriever import build_retriever

    retriever = None
    if vocab_source != "static":
        retriever = build_retriever(warehouse, requested_backend=backend, top_k=top_k)
    return RagGrounder(retriever, top_k=top_k, method=method, vocab_source=vocab_source)
