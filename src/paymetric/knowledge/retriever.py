"""Hybrid retrieval with Reciprocal Rank Fusion.

Why RRF instead of a weighted sum of scores: cosine similarities from two different
spaces are not comparable. A TF-IDF cosine of 0.31 and a dense cosine of 0.72 are
not "twice as relevant"; they are two rankings. RRF works on **ranks only**:

    score(d) = Σ_over systems  w_s / (k + rank_s(d)),   k = 60

so no normalisation is needed, a single system's runaway score cannot dominate, and
the fusion stays stable when one system degenerates (e.g. dense returns nothing
because the index fell back to sparse). The constant 60 is the value from the
original RRF paper; it flattens the tail so documents ranked 1-3 by either system
win, which matches how a corpus of a few hundred chunks behaves.

Each hit keeps its `heading_path`, so downstream code can cite the exact section.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np

from .embedder import BaseEmbedder, EmbedderChoice, select_embedder
from .store import Hit, KnowledgeStore, StoredChunk

RRF_K = 60
METHODS = ("sparse", "dense", "hybrid")


@dataclass
class RetrievalResult:
    query: str
    method: str
    hits: list[Hit] = field(default_factory=list)
    backend: str = ""
    latency_ms: float = 0.0
    degraded: bool = False
    degraded_reason: str = ""

    def as_dict(self, with_text: bool = True) -> dict[str, Any]:
        data = {
            "query": self.query,
            "method": self.method,
            "backend": self.backend,
            "latency_ms": round(self.latency_ms, 3),
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "hits": [h.as_dict() for h in self.hits],
        }
        if not with_text:
            for hit in data["hits"]:
                hit.pop("text", None)
        return data

    @property
    def refs(self) -> list[str]:
        return [h.chunk.ref for h in self.hits]


def rrf_fuse(rankings: Sequence[Sequence[Hit]], weights: Sequence[float] | None = None,
             k: int = RRF_K) -> list[Hit]:
    """Reciprocal Rank Fusion over pre-ranked hit lists.

    Ties are broken by ``(path, ordinal)`` so two runs over the same corpus produce
    the same order — without it, chunks with identical fused scores could swap.
    """
    weights = list(weights or [1.0] * len(rankings))
    if len(weights) != len(rankings):
        raise ValueError("weights must match rankings")
    acc: dict[str, float] = {}
    by_id: dict[str, Hit] = {}
    for ranking, weight in zip(rankings, weights):
        for rank, hit in enumerate(ranking, start=1):
            acc[hit.chunk.id] = acc.get(hit.chunk.id, 0.0) + weight / (k + rank)
            by_id.setdefault(hit.chunk.id, hit)
    ordered = sorted(
        acc.items(),
        key=lambda kv: (-round(kv[1], 12), by_id[kv[0]].chunk.path, by_id[kv[0]].chunk.ordinal),
    )
    return [
        Hit(chunk=by_id[cid].chunk, score=score, method="hybrid", rank=i)
        for i, (cid, score) in enumerate(ordered, start=1)
    ]


class KnowledgeRetriever:
    """Sparse + dense retrieval over an ingested knowledge base."""

    def __init__(
        self,
        store: KnowledgeStore,
        embedder: BaseEmbedder | None = None,
        choice: EmbedderChoice | None = None,
        top_k: int = 5,
    ) -> None:
        self.store = store
        self.top_k = top_k
        self.choice = choice
        self.embedder = embedder or (choice.embedder if choice else None)
        self._chunks: list[StoredChunk] | None = None

    # -- plumbing --------------------------------------------------------
    @property
    def chunks(self) -> list[StoredChunk]:
        if self._chunks is None:
            self._chunks = self.store.load_chunks()
        return self._chunks

    def invalidate(self) -> None:
        self._chunks = None

    @property
    def backend(self) -> str:
        if self.embedder is not None:
            return self.embedder.name
        backends = {c.backend for c in self.chunks if c.backend}
        return ",".join(sorted(backends)) or "none"

    def _ensure_sparse(self) -> None:
        """Re-fit the sparse embedder from the indexed corpus when needed."""
        if self.store.sparse is not None:
            return
        from .embedder import SparseEmbedder

        if not self.chunks:
            return
        self.store.sparse = SparseEmbedder().fit([c.text for c in self.chunks])

    def _dense_query_vector(self, query: str) -> np.ndarray | None:
        if self.embedder is None or self.embedder.name == "sparse":
            return None
        try:
            vec = self.embedder.embed([query], kind="query")[0]
            return np.asarray(vec, dtype=np.float64)
        except Exception:  # noqa: BLE001 - a dead backend degrades to sparse
            return None

    # -- search ----------------------------------------------------------
    def search(self, query: str, k: int | None = None, method: str = "hybrid",
               log: bool = True) -> RetrievalResult:
        method = method.lower()
        if method not in METHODS:
            raise ValueError(f"unknown retrieval method: {method}")
        k = int(k or self.top_k)
        t0 = time.perf_counter()
        chunks = self.chunks
        if not chunks:
            return RetrievalResult(query=query, method=method, backend=self.backend,
                                   latency_ms=(time.perf_counter() - t0) * 1000,
                                   degraded=True, degraded_reason="knowledge base is empty")

        rankings: list[list[Hit]] = []
        weights: list[float] = []
        degraded = False
        reason_parts: list[str] = []

        if method in ("sparse", "hybrid"):
            self._ensure_sparse()
            sparse_hits = self.store.sparse_search(query, chunks, k=max(k * 4, 20))
            rankings.append(sparse_hits)
            weights.append(1.0)
            if not sparse_hits:
                degraded = True
                reason_parts.append("sparse returned nothing")

        if method in ("dense", "hybrid"):
            qv = self._dense_query_vector(query)
            if qv is None:
                degraded = True
                reason_parts.append("dense backend unavailable (sparse only)")
            else:
                rankings.append(self.store.dense_search(qv, chunks, k=max(k * 4, 20)))
                weights.append(1.0)

        if method == "dense" and not rankings:
            hits: list[Hit] = []
        elif len(rankings) == 1:
            hits = [Hit(chunk=h.chunk, score=h.score, method=rankings[0][0].method if rankings[0] else method,
                        rank=i) for i, h in enumerate(rankings[0][:k], start=1)]
        elif method == "hybrid":
            hits = rrf_fuse(rankings, weights)[:k]
        else:  # sparse-only path already covered above
            hits = rankings[0][:k]

        latency = (time.perf_counter() - t0) * 1000
        result = RetrievalResult(
            query=query,
            method=method,
            hits=hits,
            backend=self.backend,
            latency_ms=latency,
            degraded=degraded,
            degraded_reason="; ".join(reason_parts),
        )
        if log:
            self.store.log_retrieval(query, method, self.backend, k, hits, latency)
        return result

    def search_all_methods(self, query: str, k: int = 5) -> dict[str, RetrievalResult]:
        return {m: self.search(query, k=k, method=m, log=False) for m in METHODS}


def build_retriever(
    warehouse: Any,
    corpus_texts: Sequence[str] | None = None,
    requested_backend: str | None = None,
    top_k: int = 5,
) -> KnowledgeRetriever:
    """Convenience factory: store + (auto-selected) embedder."""
    store = KnowledgeStore(warehouse)
    texts = list(corpus_texts or [c.text for c in store.load_chunks()])
    choice = select_embedder(requested=requested_backend, corpus=texts)
    return KnowledgeRetriever(store, choice=choice, top_k=top_k)
