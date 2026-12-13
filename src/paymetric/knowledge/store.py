"""Vector store on SQLite: documents, chunks, embeddings, retrieval log.

Deliberately not a vector database. A few hundred chunks means a full scan with
numpy is microseconds, and the operational cost of a second datastore (backup,
auth, version skew, migrations) dwarfs any latency win at this size. The pgvector
branch is documented in `docs/knowledge-base.md` with the threshold at which it
becomes the right answer (~10^5 chunks / multi-tenant write concurrency).

What this module *does* guarantee:

* the embedding of every chunk records the backend and model that produced it, so
  a mixed or degraded index is visible rather than assumed;
* cosine search returns the chunk's `heading_path`, so an answer can cite
  "渠道成本率口径说明 > SCD2 与费率变更" instead of a bare file name;
* every search is logged (query, method, backend, top-k ids, latency).
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

import numpy as np

from .chunker import Chunk
from .embedder import BaseEmbedder, EmbeddingResult, embed_texts


@dataclass
class StoredChunk:
    id: str
    document_id: str
    path: str
    ordinal: int
    heading_path: str
    text: str
    embedding: np.ndarray | None
    backend: str
    model: str

    @property
    def ref(self) -> str:
        return f"{self.path} > {self.heading_path}" if self.heading_path else self.path


@dataclass
class Hit:
    chunk: StoredChunk
    score: float
    method: str
    rank: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk.id,
            "path": self.chunk.path,
            "heading_path": self.chunk.heading_path,
            "ref": self.chunk.ref,
            "score": round(self.score, 6),
            "rank": self.rank,
            "method": self.method,
            "text": self.chunk.text,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class KnowledgeStore:
    def __init__(self, warehouse: Any) -> None:
        self.warehouse = warehouse
        #: sparse embedder fitted on the indexed corpus, reused for queries
        self.sparse: BaseEmbedder | None = None

    # -- ingest ----------------------------------------------------------
    def reset(self) -> None:
        self.warehouse.exec_sql(
            "DELETE FROM kb_chunk; DELETE FROM kb_document; DELETE FROM kb_retrieval_log;"
        )

    def add_documents(
        self,
        docs: Sequence[tuple[dict[str, Any], list[Chunk]]],
        embedder: BaseEmbedder,
        batch: int = 32,
    ) -> EmbeddingResult:
        """Insert (document, chunks) pairs, embedding the chunk texts once."""
        texts = [c.text for _, chunks in docs for c in chunks]
        result = embed_texts(embedder, texts) if texts else EmbeddingResult(
            vectors=np.zeros((0, 0)), backend=embedder.name, model=embedder.model, dim=0
        )
        if embedder.name == "sparse":
            self.sparse = embedder

        rows_docs: list[dict[str, Any]] = []
        rows_chunks: list[dict[str, Any]] = []
        vec_i = 0
        for meta, chunks in docs:
            rows_docs.append({**meta, "n_chunks": len(chunks), "ingested_at": _now()})
            for chunk in chunks:
                vec = result.vectors[vec_i] if result.vectors.size else None
                vec_i += 1
                rows_chunks.append(
                    {
                        "id": chunk.chunk_id,
                        "document_id": meta["id"],
                        "path": chunk.doc_path,
                        "ordinal": chunk.ordinal,
                        "heading_path": chunk.heading_path,
                        "text": chunk.text,
                        "n_chars": chunk.n_chars,
                        "embedding": json.dumps(vec.tolist()) if vec is not None else None,
                        "dim": int(len(vec)) if vec is not None else None,
                        "backend": result.backend,
                        "model": result.model,
                    }
                )

        with self.warehouse.engine.begin() as conn:
            from ..db.models import kb_chunk, kb_document

            for i in range(0, len(rows_docs), batch):
                conn.execute(kb_document.insert(), rows_docs[i : i + batch])
            for i in range(0, len(rows_chunks), batch):
                conn.execute(kb_chunk.insert(), rows_chunks[i : i + batch])
        self._record_meta(result)
        return result

    def _record_meta(self, result: EmbeddingResult) -> None:
        payload = {
            "backend": result.backend,
            "model": result.model,
            "dim": result.dim,
            "vectors": int(result.vectors.shape[0]),
            "degraded": result.degraded,
        }
        self.warehouse.exec_sql(
            "INSERT OR REPLACE INTO kb_meta (key, value) VALUES "
            f"('embedding', '{json.dumps(payload)}')"
        )

    # -- read -------------------------------------------------------------
    def documents(self) -> list[dict[str, Any]]:
        return self.warehouse.query_dicts(
            "SELECT id, path, title, n_chunks, content_hash, tags FROM kb_document ORDER BY path"
        )

    def load_chunks(self) -> list[StoredChunk]:
        rows = self.warehouse.query_dicts(
            "SELECT id, document_id, path, ordinal, heading_path, text, embedding, backend, model "
            "FROM kb_chunk ORDER BY path, ordinal"
        )
        out: list[StoredChunk] = []
        for r in rows:
            emb = None
            if r["embedding"]:
                try:
                    emb = np.asarray(json.loads(r["embedding"]), dtype=np.float64)
                except Exception:  # noqa: BLE001 - a corrupt vector is a missing vector
                    emb = None
            out.append(
                StoredChunk(
                    id=r["id"],
                    document_id=r["document_id"],
                    path=r["path"],
                    ordinal=int(r["ordinal"]),
                    heading_path=r["heading_path"] or "",
                    text=r["text"],
                    embedding=emb,
                    backend=r["backend"] or "",
                    model=r["model"] or "",
                )
            )
        return out

    def stats(self) -> dict[str, Any]:
        docs = self.warehouse.scalar("SELECT COUNT(*) FROM kb_document") or 0
        chunks = self.warehouse.scalar("SELECT COUNT(*) FROM kb_chunk") or 0
        meta_row = self.warehouse.query_dicts("SELECT value FROM kb_meta WHERE key = 'embedding'")
        meta = json.loads(meta_row[0]["value"]) if meta_row else {}
        dims = self.warehouse.query_dicts(
            "SELECT dim, COUNT(*) AS n FROM kb_chunk WHERE dim IS NOT NULL GROUP BY dim"
        )
        backends = self.warehouse.query_dicts(
            "SELECT backend, COUNT(*) AS n FROM kb_chunk GROUP BY backend"
        )
        corpus_hash = self.warehouse.scalar(
            "SELECT value FROM kb_meta WHERE key = 'corpus_hash'"
        )
        return {
            "documents": docs,
            "chunks": chunks,
            "embedding": meta,
            "dims": {str(d["dim"]): d["n"] for d in dims},
            "backends": {b["backend"]: b["n"] for b in backends},
            "corpus_hash": corpus_hash,
        }

    def set_corpus_hash(self, value: str) -> None:
        self.warehouse.exec_sql(
            "INSERT OR REPLACE INTO kb_meta (key, value) VALUES "
            f"('corpus_hash', '{value}')"
        )

    # -- search -----------------------------------------------------------
    @staticmethod
    def _rank(scores: np.ndarray, chunks: Sequence[StoredChunk], k: int) -> list[int]:
        """Deterministic top-k: score desc, then (path, ordinal) asc.

        ``np.argsort`` alone is not a stable tie-break across equal scores, which
        makes a rerun report a different rank for tied chunks (measured: recall@5
        moved by one query between two runs of the same corpus). Sorting the
        candidate list by a total order fixes it.
        """
        order = sorted(
            range(len(chunks)),
            key=lambda i: (-round(float(scores[i]), 9), chunks[i].path, chunks[i].ordinal),
        )
        return order[:k]

    def dense_search(self, query_vec: np.ndarray, chunks: Sequence[StoredChunk], k: int = 10) -> list[Hit]:
        usable = [c for c in chunks if c.embedding is not None and c.embedding.size]
        if not usable:
            return []
        matrix = np.vstack([c.embedding for c in usable])
        q = query_vec / (np.linalg.norm(query_vec) or 1.0)
        scores = matrix @ q
        return [
            Hit(chunk=usable[i], score=float(scores[i]), method="dense", rank=rank)
            for rank, i in enumerate(self._rank(scores, usable, k), start=1)
        ]

    def sparse_search(self, query: str, chunks: Sequence[StoredChunk], k: int = 10) -> list[Hit]:
        if self.sparse is None or not getattr(self.sparse, "vocab", None):
            return []
        qvec = self.sparse.embed([query])[0]
        matrix = self.sparse.embed([c.text for c in chunks])
        if matrix.size == 0:
            return []
        scores = matrix @ qvec
        order = self._rank(scores, chunks, k)
        return [
            Hit(chunk=chunks[i], score=float(scores[i]), method="sparse", rank=rank)
            for rank, i in enumerate(order, start=1)
            if scores[i] > 0
        ]

    def log_retrieval(
        self,
        query: str,
        method: str,
        backend: str,
        k: int,
        hits: Sequence[Hit],
        latency_ms: float,
    ) -> None:
        payload_ids = json.dumps([h.chunk.id for h in hits], ensure_ascii=False)
        payload_scores = json.dumps([round(h.score, 6) for h in hits])
        self.warehouse.exec_sql(
            "INSERT INTO kb_retrieval_log (query, method, backend, k, topk_ids, scores, latency_ms, created_at)"
            f" VALUES ('{_sql_escape(query)}', '{method}', '{backend}', {int(k)}, "
            f"'{_sql_escape(payload_ids)}', '{_sql_escape(payload_scores)}', {latency_ms:.3f}, '{_now()}')"
        )

    def recent_retrievals(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.warehouse.query_dicts(
            "SELECT query, method, backend, k, latency_ms, created_at "
            f"FROM kb_retrieval_log ORDER BY id DESC LIMIT {int(limit)}"
        )


def _sql_escape(text: str) -> str:
    return str(text).replace("'", "''")


def hash_document(path: str, content: bytes) -> str:
    h = hashlib.sha256()
    h.update(path.encode("utf-8"))
    h.update(content)
    return h.hexdigest()[:32]


def corpus_fingerprint(chunks: Iterable[Chunk]) -> str:
    h = hashlib.sha256()
    for c in chunks:
        h.update(c.chunk_id.encode("utf-8"))
    return h.hexdigest()[:16]
