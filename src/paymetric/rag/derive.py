"""Retrieval-derived value mapping (the part a static dictionary cannot do).

The curated `VOCABULARY` table only knows phrasings someone wrote down. This module
derives a predicate from **retrieved evidence**: find where the user's own words land
in the top chunk, then take the schema value literal that the corpus states closest
to that position.

    question: 巴西的即时支付成功率
    chunk:    ## 本地钱包：Pix
              Pix 是巴西央行主导的即时支付系统……
              - 成本率显著低于卡（本仓 `local_wallet` 1.9% vs `card` 2.9%）；
    span:     "即时支付" @ offset 42
    nearest:  local_wallet @ offset 141  (dist 99 ≤ window 200)
    →         channel = 'local_wallet'

Design constraints, all of them deliberate:

* **gated** — derivation only fills a column the curated table left empty, so it can
  never override a known mapping (and cannot regress the 63-case set);
* **one value per column** — the nearest literal wins; a chunk that mentions both
  `local_wallet` and `card` yields only the closer one;
* **lexically anchored** — the matched span must be ≥ 4 characters of real content
  (stop-gram-only matches are rejected), so "支付成功率" alone never drags in a value;
* **no phrase table** — the only inputs are the question, the retrieved text and the
  set of legal schema values (which the warehouse already fixes).
"""

from __future__ import annotations

import re
from typing import Iterable, Sequence

from ..knowledge.store import Hit

#: literal schema values that may appear verbatim in documents, with their column
_VALUE_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("country", "BR", r"\bBR\b"),
    ("country", "IN", r"\bIN\b"),
    ("country", "SG", r"\bSG\b"),
    ("country", "MX", r"\bMX\b"),
    ("country", "JP", r"\bJP\b"),
    ("country", "DE", r"\bDE\b"),
    ("country", "US", r"\bUS\b"),
    ("channel", "local_wallet", r"local_wallet"),
    ("channel", "card", r"\bcard\b"),
    ("channel", "bank_transfer", r"bank_transfer"),
    ("amount_bucket", ">=1000", r">=\s*1000"),
    ("amount_bucket", "<10", r"<\s*10\b"),
    ("card_scheme", "AMEX", r"\bAMEX\b"),
    ("card_scheme", "UNIONPAY", r"\bUNIONPAY\b"),
    ("card_scheme", "VISA", r"\bVISA\b"),
    ("card_scheme", "MASTERCARD", r"\bMASTERCARD\b"),
    ("fail_reason", "3DS_FAILED", r"3DS_FAILED"),
    ("fail_reason", "INSUFFICIENT_FUNDS", r"INSUFFICIENT_FUNDS"),
    ("fail_reason", "CHANNEL_TIMEOUT", r"CHANNEL_TIMEOUT"),
)

_COMPILED = tuple((c, v, re.compile(p)) for c, v, p in _VALUE_PATTERNS)

_CJK = r"\u4e00-\u9fff"
_STOP_GRAMS = {
    "支付", "付成", "成功", "功率", "多少", "怎么", "怎样", "什么", "最近", "上周",
    "昨天", "本月", "个月", "这个", "那个", "的是", "一下", "看看", "帮我", "查询",
    "统计", "计算", "情况", "怎么样", "如何", "哪些", "分别", "各个", "每天", "趋势",
}

MIN_SPAN_CHARS = 4        # CJK: 两个词；纯 ASCII 允许 3 个字符（如 upi）
WINDOW_CHARS = 200
MAX_FILTERS = 3

_BLOCK_CACHE: tuple[str, ...] | None = None


def blocked_phrases() -> tuple[str, ...]:
    """Vocabulary that the *planner* already owns (dimensions, metrics, aliases).

    Derivation must only fire on phrasing nobody wrote down. If the matched span is
    ordinary metric/dimension wording ("成功率对比", "小额交易"), the curated path is
    the right owner and a retrieved value would be an accident of chunk pairing.
    """
    global _BLOCK_CACHE
    if _BLOCK_CACHE is None:
        phrases: list[str] = []
        try:
            from ..semantic.registry import DIM_KEYWORDS, load_registry

            for keywords in DIM_KEYWORDS.values():
                phrases.extend(keywords)
            registry = load_registry()
            for metric in registry.all():
                phrases.extend(metric.synonyms)
                phrases.append(metric.title)
                phrases.append(metric.metric)
        except Exception:  # noqa: BLE001 - no registry is not fatal for derivation
            pass
        _BLOCK_CACHE = tuple(p for p in phrases if p)
    return _BLOCK_CACHE


def content_grams(text: str) -> set[str]:
    grams: set[str] = set()
    for run in re.findall(rf"[{_CJK}]+", text):
        grams.update(run[i : i + 2] for i in range(len(run) - 1))
    for word in re.findall(r"[a-z][a-z0-9_]+", text.lower()):
        if len(word) >= 3:
            grams.add(word)
    return grams


def _content_grams(text: str) -> set[str]:
    return content_grams(text) - _STOP_GRAMS


def best_span(question: str, text: str) -> tuple[float, int | None, str]:
    """Most specific place where the question appears in ``text``.

    Scoring is the length of the longest question substring (in characters) found
    verbatim in the text, so a 6-character phrase beats an incidental 2-character
    overlap. Returns ``(score, offset, matched_text)``; offset is ``None`` when no
    span is specific enough.
    """
    q = question.strip()
    best: tuple[int, int, str] | None = None
    lowered = text.lower()
    lowered_q = q.lower()
    for length in range(min(8, len(lowered_q)), 1, -1):
        for start in range(0, len(lowered_q) - length + 1):
            piece = lowered_q[start : start + length]
            if not _content_grams(piece):
                continue
            pos = lowered.find(piece)
            if pos >= 0:
                if best is None or length > best[0]:
                    best = (length, pos, q[start : start + length])
        if best is not None:
            break
    if best is None:
        return 0.0, None, ""
    return float(best[0]), best[1], best[2]


def strip_hints(question: str) -> str:
    """Drop evaluator-only parentheticals ("（用 0-1 之间的小数表示）")."""
    return re.sub(r"[（(][^）)]*[）)]", " ", question).strip()


def _span_is_novel(span: str, extra_blocklist: Iterable[str]) -> bool:
    ascii_only = bool(re.fullmatch(r"[A-Za-z0-9_ .\-]+", span))
    if len(span) < (3 if ascii_only else MIN_SPAN_CHARS):
        return False
    low = span.lower()
    for phrase in (*blocked_phrases(), *extra_blocklist):
        if phrase and phrase.lower() in low:
            return False
    return True


def values_near(text: str, offset: int, window: int = WINDOW_CHARS) -> list[tuple[int, str, str]]:
    """(distance, column, value) for literals near ``offset``."""
    found: list[tuple[int, str, str]] = []
    for column, value, pattern in _COMPILED:
        for match in pattern.finditer(text):
            dist = abs(match.start() - offset)
            if dist <= window:
                found.append((dist, column, value))
    return sorted(found)


def derive_filters(
    question: str,
    hits: Sequence[Hit],
    existing_columns: Iterable[str] = (),
    window: int = WINDOW_CHARS,
    max_filters: int = MAX_FILTERS,
    extra_blocklist: Iterable[str] = (),
) -> list[str]:
    """Derive predicates from retrieved evidence, skipping already-known columns."""
    taken = set(existing_columns)
    if not hits:
        return []
    # best span across the retrieved set: top-1 alone is noisy, and taking the
    # longest verbatim match is a deterministic, per-query choice
    question = strip_hints(question)
    best: tuple[float, int, str, str] | None = None
    for hit in hits:
        score, offset, span = best_span(question, hit.chunk.text)
        if offset is None:
            continue
        if best is None or score > best[0]:
            best = (score, offset, span, hit.chunk.text)
    if best is None:
        return []
    _, offset, span, text = best
    if not _span_is_novel(span, extra_blocklist):
        return []
    out: list[str] = []
    for dist, column, value in values_near(text, offset, window):
        if column in taken:
            continue
        taken.add(column)
        out.append(f"{column} = '{value}'")
        if len(out) >= max_filters:
            break
    return out
