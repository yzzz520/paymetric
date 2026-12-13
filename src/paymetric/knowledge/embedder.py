"""Pluggable embedding backends with automatic, *reported* degradation.

Three levels, chosen by availability at runtime (env `PAYMETRIC_EMBED_BACKEND`
pins one; `auto` probes in order):

1. ``ollama``        — local `nomic-embed-text` (768-d). Free, private, no rate limit.
2. ``openai_compat`` — any OpenAI-compatible ``/embeddings`` endpoint.
3. ``sparse``        — TF-IDF over character bigrams + ASCII words, pure numpy.

The rule that makes this honest: **the backend that actually produced a vector is
recorded per chunk and reported**, never inferred from configuration. A run that
silently fell back to sparse must never be described as "dense retrieval".

Chinese tokenisation for the sparse backend: CJK runs are cut into **character
bigrams** (支付 → 支付, 付成, 成功), ASCII runs into lowercase words. No jieba:
a domain dictionary would have to be maintained, and bigrams match the way these
documents are queried ("channel cost rate" / "渠道成本率" share the bigrams 渠道/成本).
"""

from __future__ import annotations

import abc
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

import numpy as np

from ..config import Settings, get_settings

BACKENDS = ("ollama", "openai_compat", "sparse")

_CJK = r"\u4e00-\u9fff"
_TOKEN_RE = re.compile(rf"[{_CJK}]+|[A-Za-z][A-Za-z0-9_]+|\d+(?:\.\d+)?")


def tokenize(text: str) -> list[str]:
    """CJK character bigrams + lowercase ASCII words/numbers."""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        piece = match.group(0)
        if re.fullmatch(rf"[{_CJK}]+", piece):
            if len(piece) == 1:
                tokens.append(piece)
            else:
                tokens.extend(piece[i : i + 2] for i in range(len(piece) - 1))
        else:
            tokens.append(piece)
    return tokens


@dataclass
class EmbeddingResult:
    vectors: np.ndarray            # (n, dim)
    backend: str                   # ollama | openai_compat | sparse
    model: str
    dim: int
    degraded: bool = False
    degraded_reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "model": self.model,
            "dim": self.dim,
            "vectors": int(self.vectors.shape[0]),
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
        }


class BaseEmbedder(abc.ABC):
    name = "base"
    model = ""

    @property
    def available(self) -> bool:
        return False

    @abc.abstractmethod
    def embed(self, texts: Sequence[str], kind: str = "document") -> np.ndarray:
        """Return one L2-normalised vector per text.

        ``kind`` is ``"document"`` or ``"query"`` — instruction-tuned embedding
        models (nomic-embed-text among them) need different task prefixes.
        """


class SparseEmbedder(BaseEmbedder):
    """TF-IDF (L2-normalised) over :func:`tokenize` output.

    The vocabulary and IDF weights are fitted on the corpus being indexed, so the
    same object must be used for documents and queries (the store keeps it alive
    for the lifetime of a search).
    """

    name = "sparse"
    model = "tfidf-charbigram"

    def __init__(self) -> None:
        self.vocab: dict[str, int] = {}
        self.idf: np.ndarray | None = None
        self._fitted = False

    @property
    def available(self) -> bool:
        return True

    def fit(self, corpus: Sequence[str]) -> "SparseEmbedder":
        df: dict[str, int] = {}
        for text in corpus:
            for token in sorted(set(tokenize(text))):   # sorted: stable accumulation order
                df[token] = df.get(token, 0) + 1
        # vocabulary order is fixed by sorting, so column indices never depend on
        # dict insertion order (which follows text order and would drift)
        self.vocab = {tok: i for i, tok in enumerate(sorted(df))}
        n = max(1, len(corpus))
        idf = np.zeros(len(self.vocab), dtype=np.float64)
        for tok, idx in self.vocab.items():
            # smoothed IDF; rounded to 6 decimals so two runs cannot differ in the
            # last bits of a float and flip a tie in the ranking
            idf[idx] = round(math.log((1 + n) / (1 + df[tok])) + 1.0, 6)
        self.idf = idf
        self._fitted = True
        return self

    def _vector(self, text: str) -> np.ndarray:
        if not self._fitted or self.idf is None:
            raise RuntimeError("sparse embedder must be fitted before use")
        vec = np.zeros(len(self.vocab), dtype=np.float64)
        counts: dict[int, int] = {}
        for token in tokenize(text):
            idx = self.vocab.get(token)
            if idx is not None:
                counts[idx] = counts.get(idx, 0) + 1
        for idx in sorted(counts):                      # fixed accumulation order
            cnt = counts[idx]
            vec[idx] = round((1.0 + math.log(cnt)) * self.idf[idx], 6)
        norm = np.linalg.norm(vec)
        return vec / norm if norm > 0 else vec

    def embed(self, texts: Sequence[str], kind: str = "document") -> np.ndarray:
        if not texts:
            return np.zeros((0, len(self.vocab)), dtype=np.float64)
        return np.vstack([self._vector(t) for t in texts])

    @property
    def dim(self) -> int:
        return len(self.vocab)


class OllamaEmbedder(BaseEmbedder):
    """Local Ollama ``/api/embeddings`` (nomic-embed-text, 768-d)."""

    name = "ollama"
    model = "nomic-embed-text"

    def __init__(self, base_url: str = "http://127.0.0.1:11434", model: str | None = None,
                 timeout_s: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model or "nomic-embed-text"
        self.timeout_s = timeout_s
        self._probed: bool | None = None

    @property
    def available(self) -> bool:
        if self._probed is None:
            self._probed = self._probe()
        return bool(self._probed)

    def _probe(self) -> bool:
        try:
            import httpx

            r = httpx.post(
                f"{self.base_url}/api/embeddings",
                json={"model": self.model, "prompt": "ping"},
                timeout=5.0,
            )
            if r.status_code != 200:
                return False
            vec = r.json().get("embedding") or []
            return len(vec) > 0
        except Exception:  # noqa: BLE001 - absence is the normal case on CI
            return False

    def embed(self, texts: Sequence[str], kind: str = "document") -> np.ndarray:
        import httpx

        # nomic-embed-text is trained with task prefixes; omitting them costs a
        # large amount of retrieval quality (measured: recall@1 27% -> 57%)
        prefix = "search_query: " if kind == "query" else "search_document: "
        rows: list[list[float]] = []
        with httpx.Client(timeout=self.timeout_s) as client:
            for text in texts:
                r = client.post(
                    f"{self.base_url}/api/embeddings",
                    json={"model": self.model, "prompt": prefix + text},
                )
                r.raise_for_status()
                rows.append(r.json()["embedding"])
        arr = np.asarray(rows, dtype=np.float64)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        return np.divide(arr, norms, out=np.zeros_like(arr), where=norms > 0)

    @property
    def dim(self) -> int:
        return 768


class OpenAICompatEmbedder(BaseEmbedder):
    """Any OpenAI-compatible ``/embeddings`` endpoint (base_url + key + model)."""

    name = "openai_compat"

    def __init__(self, settings: Settings | None = None, model: str | None = None) -> None:
        self.settings = settings or get_settings()
        self.model = model or self.settings.embed_model
        self._dim: int | None = None
        self._probed: bool | None = None

    @property
    def available(self) -> bool:
        if self._probed is None:
            self._probed = bool(self.settings.embed_api_key) and self._probe()
        return bool(self._probed)

    def _probe(self) -> bool:
        try:
            vec = self._call(["ping"])[0]
            self._dim = len(vec)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _call(self, texts: Sequence[str]) -> list[list[float]]:
        import httpx

        r = httpx.post(
            f"{self.settings.embed_base_url.rstrip('/')}/embeddings",
            headers={"Authorization": f"Bearer {self.settings.embed_api_key}"},
            json={"model": self.model, "input": list(texts)},
            timeout=self.settings.llm_timeout_s,
        )
        r.raise_for_status()
        data = r.json()["data"]
        return [row["embedding"] for row in sorted(data, key=lambda d: d.get("index", 0))]

    def embed(self, texts: Sequence[str], kind: str = "document") -> np.ndarray:
        flat: list[list[float]] = []
        for i in range(0, len(texts), 16):
            flat.extend(self._call(texts[i : i + 16]))
        arr = np.asarray(flat, dtype=np.float64)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        return np.divide(arr, norms, out=np.zeros_like(arr), where=norms > 0)

    @property
    def dim(self) -> int:
        return self._dim or 0


@dataclass
class EmbedderChoice:
    embedder: BaseEmbedder
    requested: str
    degraded: bool = False
    degraded_reason: str = ""
    probed: dict[str, bool] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested,
            "selected": self.embedder.name,
            "model": self.embedder.model,
            "dim": getattr(self.embedder, "dim", 0),
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "probed": self.probed,
        }


def select_embedder(
    settings: Settings | None = None,
    requested: str | None = None,
    corpus: Sequence[str] = (),
) -> EmbedderChoice:
    """Pick a backend, recording exactly what was probed and what won.

    ``requested`` may be a backend name or ``auto`` (default). A pinned backend
    that fails is still reported as degraded rather than silently swapped.
    """
    st = settings or get_settings()
    want = (requested or st.embed_backend or "auto").strip().lower()
    probed: dict[str, bool] = {}

    candidates: list[BaseEmbedder] = []
    if want in ("auto", "ollama"):
        candidates.append(OllamaEmbedder(base_url=st.ollama_base_url, model=st.embed_model))
    if want in ("auto", "openai_compat"):
        candidates.append(OpenAICompatEmbedder(st))
    if want in ("auto", "sparse"):
        candidates.append(SparseEmbedder())

    for cand in candidates:
        ok = cand.available
        probed[cand.name] = ok
        if ok:
            if cand.name == "sparse":
                cast = cand
                assert isinstance(cast, SparseEmbedder)
                cast.fit(list(corpus))
            degraded = want not in ("auto", cand.name)
            reason = "" if not degraded else f"pinned backend {want} unavailable, fell back to {cand.name}"
            return EmbedderChoice(cand, requested=want, degraded=degraded, degraded_reason=reason,
                                  probed=probed)

    # nothing available (only possible if sparse was pinned away) -> force sparse
    sparse = SparseEmbedder().fit(list(corpus))
    return EmbedderChoice(
        sparse,
        requested=want,
        degraded=True,
        degraded_reason=f"no backend available for {want}; forced sparse",
        probed=probed,
    )


def embed_texts(embedder: BaseEmbedder, texts: Sequence[str]) -> EmbeddingResult:
    t0 = time.perf_counter()
    vectors = embedder.embed(texts)
    dim = int(vectors.shape[1]) if vectors.ndim == 2 and vectors.size else 0
    return EmbeddingResult(
        vectors=vectors,
        backend=embedder.name,
        model=embedder.model,
        dim=dim,
        degraded=embedder.name == "sparse",
        degraded_reason="" if embedder.name != "sparse" else "sparse fallback: no dense backend available",
    )


def fingerprint(texts: Sequence[str]) -> str:
    h = hashlib.sha256()
    for t in texts:
        h.update(t.encode("utf-8"))
    return h.hexdigest()[:16]


def cosine_matrix(query: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    """Cosine similarity of one vector against rows (both already L2-normalised)."""
    if matrix.size == 0 or query.size == 0:
        return np.zeros(matrix.shape[0] if matrix.ndim else 0)
    return matrix @ query


def tokenize_many(texts: Iterable[str]) -> list[list[str]]:
    return [tokenize(t) for t in texts]


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
