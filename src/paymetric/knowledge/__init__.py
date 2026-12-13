"""Knowledge base: chunking, embedding, storage and hybrid retrieval."""

from .chunker import (
    OVERLAP_CHARS,
    TARGET_CHARS,
    Chunk,
    chunk_corpus,
    chunk_file,
    chunk_markdown,
    split_sections,
    stats,
)
from .embedder import (
    BACKENDS,
    BaseEmbedder,
    EmbedderChoice,
    EmbeddingResult,
    OllamaEmbedder,
    OpenAICompatEmbedder,
    SparseEmbedder,
    embed_texts,
    select_embedder,
    tokenize,
)
from .ingest import IngestReport, corpus_summary, ingest_corpus
from .retriever import (
    METHODS,
    RRF_K,
    KnowledgeRetriever,
    RetrievalResult,
    build_retriever,
    rrf_fuse,
)
from .store import Hit, KnowledgeStore, StoredChunk

__all__ = [
    "BACKENDS",
    "BaseEmbedder",
    "Chunk",
    "EmbedderChoice",
    "EmbeddingResult",
    "Hit",
    "IngestReport",
    "KnowledgeRetriever",
    "KnowledgeStore",
    "METHODS",
    "OVERLAP_CHARS",
    "OllamaEmbedder",
    "OpenAICompatEmbedder",
    "RRF_K",
    "RetrievalResult",
    "SparseEmbedder",
    "StoredChunk",
    "TARGET_CHARS",
    "build_retriever",
    "chunk_corpus",
    "chunk_file",
    "chunk_markdown",
    "corpus_summary",
    "embed_texts",
    "ingest_corpus",
    "rrf_fuse",
    "select_embedder",
    "split_sections",
    "tokenize",
]
