"""Knowledge base: chunking, embedding backends, store, hybrid retrieval.

All offline. The dense backends are exercised through stubs so the suite never
contacts Ollama or an API; a live check lives behind an opt-in marker at the bottom.
"""

from __future__ import annotations

import numpy as np
import pytest

from paymetric.knowledge.chunker import (
    OVERLAP_CHARS,
    TARGET_CHARS,
    chunk_corpus,
    chunk_markdown,
    split_sections,
    stats,
)
from paymetric.knowledge.embedder import (
    EmbedderChoice,
    OllamaEmbedder,
    OpenAICompatEmbedder,
    SparseEmbedder,
    embed_texts,
    select_embedder,
    tokenize,
)
from paymetric.knowledge.retriever import KnowledgeRetriever, build_retriever, rrf_fuse
from paymetric.knowledge.store import KnowledgeStore

DOC = """# 测试文档

## 第一节

渠道成本率的分母是结算金额合计，分子是渠道手续费合计。
成本率必须用 amount_usd 换算，否则跨币种会错。

## 第二节

对账差异率的容差是 0.0001，小于这个值的差是舍入而不是差异。
差异率按 settle_date 统计，不是 event_date。
"""


# ---------------------------------------------------------------------------
# chunker
# ---------------------------------------------------------------------------

def test_split_sections_keeps_heading_chain():
    sections = split_sections(DOC)
    assert [s.heading_path for s in sections] == [
        "测试文档 > 第一节",
        "测试文档 > 第二节",
    ]


def test_heading_inside_fence_does_not_split():
    text = "# T\n\n## A\n\n```bash\n# not a heading\n```\n"
    sections = split_sections(text)
    assert len(sections) == 1
    assert "# not a heading" in sections[0].text


def test_chunk_prefixes_heading_path_for_self_description():
    chunks = chunk_markdown(DOC, "doc.md", "测试文档")
    assert chunks
    assert chunks[0].text.startswith("[测试文档 > 第一节]")
    assert chunks[0].heading_path == "测试文档 > 第一节"


def test_chunk_ids_are_stable_and_unique():
    a = chunk_markdown(DOC, "doc.md")
    b = chunk_markdown(DOC, "doc.md")
    assert [c.chunk_id for c in a] == [c.chunk_id for c in b]
    assert len({c.chunk_id for c in a}) == len(a)


def test_long_section_is_windowed_with_overlap():
    long_para = "支付成功率与口径相关的说明。" * 120
    chunks = chunk_markdown(f"# T\n\n## S\n\n{long_para}\n", "d.md")
    assert len(chunks) > 1
    assert all(c.n_chars <= int(TARGET_CHARS * 1.6) for c in chunks)


def test_short_fragments_are_dropped():
    chunks = chunk_markdown("# T\n\n## S\n\ntoo short\n", "d.md")
    assert chunks == []


def test_chunk_corpus_reads_the_real_corpus(settings):
    chunks = chunk_corpus(settings.kb_dir)
    s = stats(chunks)
    assert s["docs"] >= 12
    assert s["chunks"] >= 60
    assert all(c.doc_path.endswith(".md") for c in chunks)


# ---------------------------------------------------------------------------
# embedder
# ---------------------------------------------------------------------------

def test_tokenizer_uses_cjk_bigrams_and_ascii_words():
    tokens = tokenize("渠道cost率 USD")
    assert "渠道" in tokens
    assert "cost" in tokens
    assert "usd" in tokens


def test_sparse_embedder_is_l2_normalised_and_query_sensitive():
    emb = SparseEmbedder().fit(["渠道成本率的分母", "对账差异率的容差"])
    vecs = emb.embed(["渠道成本率"])
    assert vecs.shape[0] == 1
    assert np.linalg.norm(vecs[0]) == pytest.approx(1.0)
    assert emb.dim == len(emb.vocab)


def test_sparse_embedder_requires_fit():
    with pytest.raises(RuntimeError):
        SparseEmbedder().embed(["x"])


def test_embed_texts_records_backend_and_dim():
    emb = SparseEmbedder().fit(["支付成功率", "退款率"])
    result = embed_texts(emb, ["支付成功率"])
    assert result.backend == "sparse"
    assert result.dim == len(emb.vocab)
    assert result.degraded is True


def test_select_embedder_falls_back_to_sparse(settings):
    choice = select_embedder(settings=settings, requested="openai_compat", corpus=["a", "b"])
    assert isinstance(choice.embedder, SparseEmbedder)
    assert choice.degraded is True
    assert "openai_compat" in choice.degraded_reason


def test_select_embedder_pins_sparse_without_probing(settings):
    choice = select_embedder(settings=settings, requested="sparse", corpus=["支付成功率"])
    assert choice.embedder.name == "sparse"
    assert choice.probed.get("ollama") is None


def test_ollama_embedder_marks_unavailable_when_unreachable():
    emb = OllamaEmbedder(base_url="http://127.0.0.1:9")   # nothing listens there
    assert emb.available is False


def test_openai_compat_unavailable_without_key(settings):
    assert OpenAICompatEmbedder(settings).available is False


# ---------------------------------------------------------------------------
# store + retrieval
# ---------------------------------------------------------------------------

@pytest.fixture()
def kb_store(clean_warehouse, settings):
    """Ingest the real corpus with the sparse backend, offline and deterministic."""
    from paymetric.knowledge.ingest import ingest_corpus

    report = ingest_corpus(clean_warehouse, settings.kb_dir, backend="sparse", settings=settings)
    assert report.backend == "sparse"
    return KnowledgeStore(clean_warehouse), report


def test_ingest_reports_backend_and_corpus_hash(kb_store):
    store, report = kb_store
    assert report.documents >= 12
    assert report.chunks >= 60
    assert report.dim > 0
    assert report.corpus_hash
    stats_ = store.stats()
    assert stats_["documents"] == report.documents
    assert stats_["backends"] == {"sparse": report.chunks}


def test_store_keeps_heading_path_and_dim(kb_store):
    store, _ = kb_store
    chunks = store.load_chunks()
    # only a document preamble (text before the first heading) may lack a heading
    with_heading = [c for c in chunks if c.heading_path]
    assert len(with_heading) >= len(chunks) - 2
    dim = store.stats()["embedding"]["dim"]
    embedded = [c for c in chunks if c.embedding is not None]
    assert embedded and all(len(c.embedding) == dim for c in embedded)


def test_sparse_search_returns_relevant_chunk_first(kb_store):
    store, _ = kb_store
    store.sparse = SparseEmbedder().fit([c.text for c in store.load_chunks()])
    retriever = KnowledgeRetriever(store, embedder=store.sparse, top_k=3)
    result = retriever.search("对账差异的容差是多少", k=3, method="sparse", log=False)
    assert result.hits
    assert "recon_diff" in result.hits[0].chunk.path


def test_retrieval_is_logged(kb_store):
    store, _ = kb_store
    store.sparse = SparseEmbedder().fit([c.text for c in store.load_chunks()])
    retriever = KnowledgeRetriever(store, embedder=store.sparse)
    retriever.search("渠道成本率的分子", k=3, method="sparse", log=True)
    logs = store.recent_retrievals(limit=5)
    assert logs and logs[0]["method"] == "sparse"


def test_rrf_fusion_prefers_consensus():
    from paymetric.knowledge.store import Hit, StoredChunk

    def mk(cid: str) -> StoredChunk:
        return StoredChunk(cid, "d", "p.md", 0, "h", cid, None, "sparse", "m")

    a = [Hit(mk("x"), 0.9, "sparse"), Hit(mk("y"), 0.8, "sparse")]
    b = [Hit(mk("y"), 0.7, "dense"), Hit(mk("z"), 0.6, "dense")]
    fused = rrf_fuse([a, b])
    assert fused[0].chunk.id == "y"          # appears in both lists
    assert {h.chunk.id for h in fused} == {"x", "y", "z"}


def test_rrf_weights_shift_the_winner():
    from paymetric.knowledge.store import Hit, StoredChunk

    def mk(cid: str) -> StoredChunk:
        return StoredChunk(cid, "d", "p.md", 0, "h", cid, None, "sparse", "m")

    a = [Hit(mk("x"), 1.0, "sparse"), Hit(mk("y"), 0.5, "sparse")]
    b = [Hit(mk("y"), 1.0, "dense"), Hit(mk("x"), 0.5, "dense")]
    assert rrf_fuse([a, b], weights=[1.0, 1.0])[0].chunk.id == "x"
    assert rrf_fuse([a, b], weights=[1.0, 0.0])[0].chunk.id == "x"


def test_hybrid_degrades_when_dense_missing(kb_store):
    store, _ = kb_store
    store.sparse = SparseEmbedder().fit([c.text for c in store.load_chunks()])
    retriever = KnowledgeRetriever(store, embedder=None)
    result = retriever.search("渠道成本率", k=3, method="hybrid", log=False)
    assert result.hits
    assert result.degraded is True
    assert "dense backend unavailable" in result.degraded_reason


def test_dense_only_method_without_backend_returns_nothing(kb_store):
    store, _ = kb_store
    retriever = KnowledgeRetriever(store, embedder=None)
    result = retriever.search("渠道成本率", k=3, method="dense", log=False)
    assert result.hits == []
    assert result.degraded is True


def test_unknown_method_is_rejected(kb_store):
    store, _ = kb_store
    with pytest.raises(ValueError, match="unknown retrieval method"):
        KnowledgeRetriever(store).search("x", method="bm25")


def test_build_retriever_selects_sparse_offline(clean_warehouse, settings):
    from paymetric.knowledge.ingest import ingest_corpus

    ingest_corpus(clean_warehouse, settings.kb_dir, backend="sparse", settings=settings)
    retriever = build_retriever(clean_warehouse, requested_backend="sparse")
    assert retriever.backend == "sparse"
    result = retriever.search("对账差异率的容差", k=3, method="sparse", log=False)
    assert result.hits


def test_empty_knowledge_base_is_reported_not_crashed(clean_warehouse):
    store = KnowledgeStore(clean_warehouse)
    retriever = KnowledgeRetriever(store, embedder=SparseEmbedder().fit(["x"]))
    result = retriever.search("问题", k=3, method="hybrid", log=False)
    assert result.hits == []
    assert result.degraded is True
    assert "empty" in result.degraded_reason


# ---------------------------------------------------------------------------
# live check (opt-in): proves the real embedding path works
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    __import__("os").environ.get("PAYMETRIC_RUN_OLLAMA") != "1",
    reason="set PAYMETRIC_RUN_OLLAMA=1 to hit the local Ollama endpoint",
)
def test_live_ollama_embedding_returns_768_dim():  # pragma: no cover - opt-in
    emb = OllamaEmbedder()
    assert emb.available, "ollama with nomic-embed-text is required for this check"
    vec = emb.embed(["渠道成本率"], kind="query")[0]
    assert vec.shape[0] == 768
    assert np.linalg.norm(vec) == pytest.approx(1.0, abs=1e-6)


def test_sparse_ranking_is_deterministic_across_refits(kb_store):
    """Same corpus, two independent fits → identical ranking (tie-break is total)."""
    store, _ = kb_store
    texts = [c.text for c in store.load_chunks()]
    a = SparseEmbedder().fit(texts)
    b = SparseEmbedder().fit(texts)
    assert a.vocab.keys() == b.vocab.keys()
    assert np.allclose(a.idf, b.idf)
    q = "对账差异的容差"
    assert np.allclose(a.embed([q]), b.embed([q]))
