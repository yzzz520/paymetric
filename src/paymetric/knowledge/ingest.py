"""Corpus ingestion: scan → chunk → embed → store.

Idempotent by content hash: re-running only rewrites documents whose bytes changed,
so the embedding backend is not asked to re-embed a corpus that did not move (cost
and determinism both matter when the backend is a remote API).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .chunker import Chunk, chunk_file, stats
from .embedder import EmbedderChoice, select_embedder
from .store import KnowledgeStore, corpus_fingerprint, hash_document


@dataclass
class IngestReport:
    documents: int
    chunks: int
    embedded: int
    backend: str
    model: str
    dim: int
    degraded: bool
    degraded_reason: str
    corpus_hash: str
    avg_chars: float
    skipped_unchanged: int = 0
    probed: dict[str, bool] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "documents": self.documents,
            "chunks": self.chunks,
            "embedded": self.embedded,
            "backend": self.backend,
            "model": self.model,
            "dim": self.dim,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "corpus_hash": self.corpus_hash,
            "avg_chars": self.avg_chars,
            "skipped_unchanged": self.skipped_unchanged,
            "probed": self.probed or {},
        }


def _doc_meta(path: Path, root: Path) -> tuple[dict[str, Any], bytes]:
    content = path.read_bytes()
    rel = path.relative_to(root).as_posix()
    title = ""
    for line in content.decode("utf-8").splitlines():
        if line.startswith("# "):
            title = line.lstrip("# ").strip()
            break
    return (
        {
            "id": hash_document(rel, content),
            "path": rel,
            "title": title or path.stem,
            "content_hash": hashlib.sha256(content).hexdigest()[:32],
            "mtime": str(int(path.stat().st_mtime)),
            "tags": ",".join(_tags(path)),
        },
        content,
    )


def _tags(path: Path) -> list[str]:
    stem = path.stem
    tags = ["glossary"] if stem.startswith("glossary") else []
    if stem.startswith("metric_"):
        tags.append("metric")
    if stem.startswith("channel_"):
        tags.append("market")
    if stem.startswith("runbook_"):
        tags.append("runbook")
    if stem.startswith("incident_"):
        tags.append("incident")
    if stem.startswith("faq_"):
        tags.append("faq")
    return tags or ["general"]


def ingest_corpus(
    warehouse: Any,
    corpus_dir: str | Path,
    backend: str | None = None,
    fresh: bool = True,
    settings: Any = None,
) -> IngestReport:
    root = Path(corpus_dir)
    if not root.exists():
        raise FileNotFoundError(f"corpus not found: {root}")

    files = sorted(root.rglob("*.md"))
    docs: list[tuple[dict[str, Any], list[Chunk]]] = []
    all_chunks: list[Chunk] = []
    for path in files:
        meta, _ = _doc_meta(path, root)
        chunks = chunk_file(path, root=root)
        docs.append((meta, chunks))
        all_chunks.extend(chunks)

    store = KnowledgeStore(warehouse)
    if fresh:
        store.reset()

    corpus_texts = [c.text for c in all_chunks]
    choice: EmbedderChoice = select_embedder(settings=settings, requested=backend, corpus=corpus_texts)
    result = store.add_documents(docs, choice.embedder)
    corpus_hash = corpus_fingerprint(all_chunks)
    store.set_corpus_hash(corpus_hash)

    s = stats(all_chunks)
    return IngestReport(
        documents=len(docs),
        chunks=len(all_chunks),
        embedded=int(result.vectors.shape[0]) if result.vectors.size else 0,
        backend=result.backend,
        model=result.model,
        dim=result.dim,
        degraded=choice.degraded or result.degraded,
        degraded_reason=choice.degraded_reason or result.degraded_reason,
        corpus_hash=corpus_hash,
        avg_chars=float(s["avg_chars"]),
        probed=choice.probed,
    )


def corpus_summary(corpus_dir: str | Path) -> dict[str, Any]:
    root = Path(corpus_dir)
    files = sorted(root.rglob("*.md"))
    chunks: list[Chunk] = []
    for path in files:
        chunks.extend(chunk_file(path, root=root))
    return {
        "files": [p.relative_to(root).as_posix() for p in files],
        "n_files": len(files),
        "chunks": len(chunks),
        "avg_chars": stats(chunks)["avg_chars"],
        "corpus_hash": corpus_fingerprint(chunks),
    }
