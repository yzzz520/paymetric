"""RAG grounding: vocabulary bridge, filter safety, context block, pipeline wiring."""

from __future__ import annotations
import pathlib

import pytest

from paymetric.knowledge.ingest import ingest_corpus
from paymetric.knowledge.retriever import build_retriever
from paymetric.knowledge.store import Hit, StoredChunk
from paymetric.rag.context import (
    VOCABULARY,
    RagContext,
    RagGrounder,
    extract_filters,
)


def _hit(text: str, path: str = "glossary.md", heading: str = "国家与币种对照") -> Hit:
    chunk = StoredChunk("c1", "d1", path, 0, heading, text, None, "sparse", "m")
    return Hit(chunk, 0.5, "sparse", 1)


@pytest.fixture()
def grounded(clean_warehouse, settings):
    ingest_corpus(clean_warehouse, settings.kb_dir, backend="sparse", settings=settings)
    retriever = build_retriever(clean_warehouse, requested_backend="sparse", top_k=3)
    return RagGrounder(retriever, top_k=3, method="sparse")


# ---------------------------------------------------------------------------
# vocabulary bridge
# ---------------------------------------------------------------------------

def test_extract_filters_maps_market_vocabulary():
    hit = _hit("Pix 是巴西的本地钱包，UPI 是印度的本地钱包。新加坡使用 SGD。")
    filters = extract_filters("巴西 Pix 的支付成功率", [hit], corpus_text=hit.chunk.text)
    assert "country = 'BR'" in filters
    assert "channel = 'local_wallet'" in filters


def test_extract_filters_requires_question_alias():
    hit = _hit("巴西的本地钱包是 Pix")
    assert extract_filters("最近7天各渠道的成功率", [hit], corpus_text=hit.chunk.text) == []


def test_extract_filters_requires_kb_corroboration():
    """No alias in the corpus → refuse to invent a predicate."""
    assert extract_filters("巴西的成功率", [], corpus_text="完全无关的内容") == []


def test_extract_filters_handles_bucket_aliases():
    hit = _hit("小额交易指 amount_bucket 为 <10 的交易")
    filters = extract_filters("小额交易的支付成功率", [hit], corpus_text=hit.chunk.text)
    assert "amount_bucket = '<10'" in filters


def test_extract_filters_deduplicates():
    hit = _hit("巴西 Brazil BR 新加坡 Singapore SG", path="glossary.md")
    filters = extract_filters("巴西和新加坡", [hit], corpus_text=hit.chunk.text)
    assert filters.count("country = 'BR'") == 1


def test_vocabulary_values_are_schema_literal_safe():
    """No value may contain a quote: these strings are spliced into SQL."""
    for column, value, aliases in VOCABULARY:
        assert "'" not in value and "'" not in column, (column, value)
        assert aliases


# ---------------------------------------------------------------------------
# context block
# ---------------------------------------------------------------------------

def test_prompt_block_cites_heading_paths():
    ctx = RagContext(
        query="q",
        hits=[_hit("渠道成本率的分母是结算金额", path="metric_channel_cost.md", heading="费率构成")],
        filters=["country = 'BR'"],
    )
    block = ctx.prompt_block()
    assert "metric_channel_cost.md > 费率构成" in block
    assert "Apply these filters" in block
    assert "country = 'BR'" in block


def test_prompt_block_respects_char_budget():
    long_text = "x" * 2000
    ctx = RagContext(query="q", hits=[_hit(long_text)])
    assert len(ctx.prompt_block(max_chars=300)) < 350


def test_prompt_block_empty_without_hits():
    assert RagContext(query="q").prompt_block() == ""


def test_rag_context_serialises_without_text_by_default():
    ctx = RagContext(query="q", hits=[_hit("abc")], filters=["f"])
    data = ctx.as_dict()
    assert data["refs"]
    assert "text" not in data["hits"][0]
    assert "text" in ctx.as_dict(with_text=True)["hits"][0]


# ---------------------------------------------------------------------------
# grounder over the real corpus
# ---------------------------------------------------------------------------

def test_grounder_returns_hits_and_notes(grounded):
    ctx = grounded.ground("为什么 PENDING 要计入成功率分母")
    assert ctx.hits
    assert any("metric_" in ref for ref in ctx.refs)


def test_grounder_marks_degraded_when_dense_missing(clean_warehouse, settings):
    from paymetric.knowledge.ingest import ingest_corpus
    from paymetric.knowledge.retriever import build_retriever
    from paymetric.rag.context import RagGrounder

    ingest_corpus(clean_warehouse, settings.kb_dir, backend="sparse", settings=settings)
    retriever = build_retriever(clean_warehouse, requested_backend="sparse", top_k=3)
    grounder = RagGrounder(retriever, top_k=3, method="hybrid")
    ctx = grounder.ground("对账差异的容差是多少")
    assert ctx.degraded is True
    assert "dense" in ctx.degraded_reason


def test_grounder_filters_for_pix_question(grounded):
    ctx = grounded.ground("巴西 Pix 的支付成功率是多少")
    assert "country = 'BR'" in ctx.filters
    assert "channel = 'local_wallet'" in ctx.filters


def test_grounder_filters_are_absent_for_plain_question(grounded):
    ctx = grounded.ground("最近7天各渠道的支付成功率")
    assert ctx.filters == []


# ---------------------------------------------------------------------------
# pipeline wiring
# ---------------------------------------------------------------------------

def test_engine_applies_rag_filters_to_the_compiled_sql(warehouse, registry, anchor, grounded):
    from paymetric.nl2sql.executor import NLQueryEngine

    engine = NLQueryEngine(warehouse, registry, anchor=anchor, grounder=grounded)
    res = engine.ask("巴西 Pix 的支付成功率是多少")
    assert res.status == "ok"
    assert "country = 'BR'" in res.sql
    assert "channel = 'local_wallet'" in res.sql
    assert res.rag and res.rag["filters"]


def test_engine_without_grounder_has_no_rag_block(warehouse, registry, anchor):
    from paymetric.nl2sql.executor import NLQueryEngine

    res = NLQueryEngine(warehouse, registry, anchor=anchor).ask("巴西 Pix 的支付成功率是多少")
    assert res.rag is None
    assert "country = 'BR'" not in (res.sql or "")


def test_rag_filters_survive_validation(warehouse, registry, anchor, grounded):
    from paymetric.nl2sql.executor import NLQueryEngine

    engine = NLQueryEngine(warehouse, registry, anchor=anchor, grounder=grounded)
    res = engine.ask("印度 UPI 的授权通过率")
    assert res.status == "ok"
    stage = {s.stage: s for s in res.stages}["validate"]
    assert stage.ok, stage.detail


def test_retrieval_is_logged_for_the_api(warehouse, registry, anchor, grounded):
    from paymetric.knowledge.store import KnowledgeStore
    from paymetric.nl2sql.executor import NLQueryEngine

    engine = NLQueryEngine(warehouse, registry, anchor=anchor, grounder=grounded)
    engine.ask("对账差异的容差是多少")
    # read the log from the same warehouse the grounder writes to
    logs = grounded.retriever.store.recent_retrievals(limit=3)
    assert logs


# ---------------------------------------------------------------------------
# control arm: static vocabulary (no retrieval)
# ---------------------------------------------------------------------------

def test_static_grounder_returns_same_filters_without_retrieval(grounded):
    from paymetric.rag.context import RagGrounder, alias_only_filters

    static = RagGrounder(None, vocab_source="static")
    q = "巴西 Pix 的支付成功率是多少"
    ctx = static.ground(q)
    assert ctx.hits == []                      # nothing retrieved
    assert ctx.method == "static"
    assert ctx.filters == alias_only_filters(q)
    assert ctx.filters == grounded.ground(q).filters   # same mapping, different source


def test_static_grounder_skips_corpus_corroboration():
    """The control arm has no guard: it maps on alias alone."""
    from paymetric.rag.context import RagGrounder

    static = RagGrounder(None, vocab_source="static")
    assert static.ground("墨西哥的成功率").filters == ["country = 'MX'"]
    # the kb path would refuse the same mapping if the corpus did not document it
    assert extract_filters("墨西哥的成功率", [], corpus_text="无关内容") == []


def test_static_grounder_prompt_block_is_empty():
    from paymetric.rag.context import RagGrounder

    ctx = RagGrounder(None, vocab_source="static").ground("巴西 Pix 的成功率")
    assert ctx.prompt_block() == ""
    assert ctx.as_dict()["filters"]


# ---------------------------------------------------------------------------
# retrieval-derived mapping (rag/derive.py) + the 12-case hard subset
# ---------------------------------------------------------------------------

def test_best_span_prefers_the_longest_verbatim_match():
    from paymetric.rag.derive import best_span

    text = "Pix 是巴西央行主导的即时支付系统，2020 年上线。"
    score, offset, span = best_span("巴西的即时支付成功率是多少", text)
    assert "即时支付" in span          # the phrase, not an incidental 2-char overlap
    assert score >= 4 and offset is not None


def test_best_span_rejects_two_char_overlap():
    from paymetric.rag.derive import best_span

    assert best_span("支付耗时", "对账差异率的容差是 0.0001")[1] is None


def test_derive_filters_takes_nearest_value_one_per_column():
    from paymetric.knowledge.store import Hit, StoredChunk
    from paymetric.rag.derive import derive_filters

    text = ("Pix 是巴西央行主导的即时支付系统。\n"
            "- 成本率低于卡（本仓 `local_wallet` 1.9% vs `card` 2.9%）；")
    hit = Hit(StoredChunk("c", "d", "channel_brazil.md", 0, "本地钱包：Pix", text, None, "sparse", "m"),
              1.0, "sparse", 1)
    filters = derive_filters("巴西的即时支付成功率", [hit])
    assert "channel = 'local_wallet'" in filters
    assert sum(1 for f in filters if f.startswith("channel = ")) == 1   # nearest wins


def test_derive_filters_is_gated_by_blocked_phrases():
    from paymetric.knowledge.store import Hit, StoredChunk
    from paymetric.rag.derive import derive_filters

    text = "各渠道的成功率对比上一周期时要注意口径。本仓 `card` 2.9%。"
    hit = Hit(StoredChunk("c", "d", "x.md", 0, "h", text, None, "sparse", "m"), 1.0, "sparse", 1)
    # "成功率" is metric vocabulary → derivation must not fire
    assert derive_filters("最近7天各渠道成功率对比上一周期", [hit]) == []


def test_derive_filters_skips_columns_already_mapped():
    from paymetric.knowledge.store import Hit, StoredChunk
    from paymetric.rag.derive import derive_filters

    text = "Pix 是巴西央行主导的即时支付系统，本仓 `local_wallet` 1.9%。"
    hit = Hit(StoredChunk("c", "d", "p.md", 0, "h", text, None, "sparse", "m"), 1.0, "sparse", 1)
    assert derive_filters("巴西的即时支付", [hit], existing_columns=["channel"]) == []


def test_hard_subset_is_isolated_from_the_main_set():
    import json

    root = pathlib.Path(__file__).resolve().parents[1]
    hard = json.loads((root / "evals" / "kb_hard_cases.json").read_text(encoding="utf-8"))
    main = json.loads((root / "evals" / "text2sql_cases.json").read_text(encoding="utf-8"))
    assert hard["meta"]["count"] == len(hard["cases"]) == 12
    assert all(c["type"] == "kb_hard" for c in hard["cases"])
    main_ids = {c["id"] for c in main["cases"]}
    assert not ({c["id"] for c in hard["cases"]} & main_ids)
    assert all("{X}" not in c["golden_sql"] for c in hard["cases"])
