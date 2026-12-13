"""Metric registry: loading, governance checks, hybrid retrieval.

Retrieval is hybrid on purpose. Exact synonym matching answers "支付成功率" and
"success rate" perfectly and cheaply; character n-gram cosine covers the long
tail the synonym list will never enumerate ("通道通过情况怎么样"). Neither alone
is enough: pure keyword matching misses paraphrases, pure fuzzy matching happily
returns *chargeback* when asked about *refund*.

The registry is also the governance gate. Loading a directory reports:

* ``duplicate_metric`` — the same metric name defined twice (last writer would
  otherwise win silently);
* ``synonym_collision`` — one phrase claimed by two metrics, which is exactly
  how two teams end up quoting different numbers for "成功率";
* ``invalid_definition`` — a YAML that fails DSL validation (surfaced, not
  swallowed, so CI can fail on it).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from math import sqrt
from pathlib import Path
from typing import Any, Iterable

import yaml

from ..config import get_settings
from .model import KNOWN_DIMENSIONS, MetricDef

#: Business vocabulary -> semantic dimension. Order matters for output.
DIM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "country": ("国家", "国别", "地区", "市场", "country", "countries"),
    "region": ("区域", "大区", "region"),
    "risk_level": ("风险等级", "风险级别", "risk level", "risk"),
    "channel": ("渠道", "通道", "支付方式", "channel"),
    "channel_type": ("渠道类型", "channel type"),
    "card_scheme": ("卡种", "卡组织", "卡类型", "银行卡类型", "card scheme", "scheme"),
    "amount_bucket": ("金额段", "金额区间", "金额档", "客单价区间", "amount bucket", "amount range"),
    "merchant_id": ("商户", "商家", "客户", "merchant"),
    "industry": ("行业", "业态", "industry"),
    "currency": ("币种", "货币", "currency"),
}

_NORM_RE = re.compile(r"[\s，。？！,\.\?!:：;；、\-—_/()（）\"'“”‘’]+")


def normalize(text: str) -> str:
    return _NORM_RE.sub("", str(text).lower())


def char_ngrams(text: str, n: int = 3) -> set[str]:
    t = normalize(text)
    if len(t) <= n:
        return {t} if t else set()
    return {t[i : i + n] for i in range(len(t) - n + 1)}


def cosine(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (sqrt(len(a)) * sqrt(len(b)))


def longest_common_substring_len(a: str, b: str) -> int:
    """Length of the longest shared contiguous substring (normalised inputs).

    Chinese metric names are short compounds ("拒付率", "退款率"), so a shared
    two-character run such as "拒付" is a far stronger signal than any n-gram
    cosine — the vectors are simply too sparse to rank a 3-character term.
    """
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


@dataclass
class RegistryIssue:
    level: str  # error | warning
    code: str
    detail: str
    metric: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"level": self.level, "code": self.code, "detail": self.detail, "metric": self.metric}


@dataclass
class MetricMatch:
    metric: MetricDef
    score: float
    matched_on: str
    strategy: str  # exact | substring | ngram

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric.metric,
            "title": self.metric.title,
            "score": round(self.score, 4),
            "matched_on": self.matched_on,
            "strategy": self.strategy,
        }


@dataclass
class MetricRegistry:
    metrics: dict[str, MetricDef] = field(default_factory=dict)
    issues: list[RegistryIssue] = field(default_factory=list)
    source_files: dict[str, str] = field(default_factory=dict)

    # ---- loading -------------------------------------------------------
    @classmethod
    def load(cls, metrics_dir: str | Path | None = None, strict: bool = False) -> "MetricRegistry":
        d = Path(metrics_dir) if metrics_dir else get_settings().metrics_dir
        reg = cls()
        if not d.exists():
            raise FileNotFoundError(f"metrics directory not found: {d}")
        for path in sorted(d.glob("*.yaml")):
            reg._load_file(path)
        for path in sorted(d.glob("*.yml")):
            reg._load_file(path)
        if strict and any(i.level == "error" for i in reg.issues):
            raise ValueError("registry has errors: " + "; ".join(i.detail for i in reg.issues))
        return reg

    def _load_file(self, path: Path) -> None:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            self.issues.append(
                RegistryIssue("error", "invalid_definition", f"{path.name}: not a mapping", None)
            )
            return
        try:
            m = MetricDef(**raw)
        except Exception as exc:  # noqa: BLE001 - surfaced as a governance issue
            self.issues.append(
                RegistryIssue("error", "invalid_definition", f"{path.name}: {exc}", raw.get("metric"))
            )
            return
        if m.metric in self.metrics:
            self.issues.append(
                RegistryIssue(
                    "error",
                    "duplicate_metric",
                    f"{m.metric} defined in both {self.source_files.get(m.metric)} and {path.name}",
                    m.metric,
                )
            )
            return
        # synonym collisions against everything loaded so far
        mine = {normalize(s): s for s in m.synonyms}
        for other in self.metrics.values():
            theirs = {normalize(s): s for s in other.synonyms}
            for key in set(mine) & set(theirs):
                if key and len(key) >= 2:
                    self.issues.append(
                        RegistryIssue(
                            "warning",
                            "synonym_collision",
                            f"synonym {mine[key]!r} claimed by both {other.metric} and {m.metric}",
                            m.metric,
                        )
                    )
        self.metrics[m.metric] = m
        self.source_files[m.metric] = path.name

    # ---- access --------------------------------------------------------
    def __len__(self) -> int:
        return len(self.metrics)

    def __contains__(self, name: str) -> bool:
        return name in self.metrics

    def get(self, name: str) -> MetricDef:
        try:
            return self.metrics[name]
        except KeyError as exc:
            raise KeyError(f"unknown metric: {name}") from exc

    def names(self) -> list[str]:
        return sorted(self.metrics)

    def all(self) -> list[MetricDef]:
        return [self.metrics[n] for n in self.names()]

    def by_domain(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for m in self.all():
            out.setdefault(m.domain, []).append(m.metric)
        return out

    def validate(self) -> list[RegistryIssue]:
        """Extra whole-registry checks that single-file validation cannot do."""
        issues = list(self.issues)
        seen_synonyms: dict[str, str] = {}
        for m in self.all():
            for syn in [m.metric, m.title, *m.synonyms]:
                key = normalize(syn)
                if not key:
                    continue
                owner = seen_synonyms.get(key)
                if owner and owner != m.metric:
                    issues.append(
                        RegistryIssue(
                            "warning",
                            "synonym_collision",
                            f"{syn!r} maps to both {owner} and {m.metric}",
                            m.metric,
                        )
                    )
                else:
                    seen_synonyms[key] = m.metric
        return issues

    # ---- retrieval -----------------------------------------------------
    def match(
        self,
        query: str,
        top_k: int = 3,
        threshold: float = 0.35,
    ) -> list[MetricMatch]:
        q = normalize(query)
        if not q:
            return []
        q_grams = char_ngrams(query)
        results: list[MetricMatch] = []
        for m in self.all():
            best: MetricMatch | None = None
            for field_value in m.search_text():
                cand = normalize(field_value)
                if not cand:
                    continue
                if cand == q:
                    score, strategy = 1.0, "exact"
                elif cand in q:
                    # longer phrase inside the question is a stronger signal
                    score = 0.80 + 0.19 * min(1.0, len(cand) / max(1, len(q)))
                    strategy = "substring"
                elif q in cand and len(q) >= 4:
                    score = 0.62
                    strategy = "substring"
                else:
                    lcs = longest_common_substring_len(q, cand)
                    if lcs >= 2 and lcs >= 0.5 * len(cand):
                        # shared 2+ char compound: "拒付" inside "拒付率"
                        score = 0.55 + 0.10 * (lcs / len(cand))
                        strategy = "substring"
                    else:
                        score = 0.55 * cosine(q_grams, char_ngrams(field_value))
                        score += 0.15 * SequenceMatcher(None, q, cand).ratio()
                        strategy = "ngram"
                if best is None or score > best.score:
                    best = MetricMatch(m, score, field_value, strategy)
            if best and best.score >= threshold:
                results.append(best)
        results.sort(key=lambda r: (-r.score, r.metric.metric))
        return results[:top_k]

    def resolve_dimensions(self, text: str) -> list[tuple[str, str]]:
        """Return (dimension, keyword) ordered by first mention in the question.

        A keyword whose span is *inside* an already-accepted keyword's span is
        dropped: in "各渠道类型的退款率" the substring "渠道" must not add a second
        grouping dimension on top of "渠道类型".
        """
        found: list[tuple[int, int, str, str]] = []
        lowered = str(text).lower()
        for dim, keywords in DIM_KEYWORDS.items():
            for kw in keywords:
                idx = lowered.find(kw.lower())
                if idx >= 0:
                    found.append((idx, idx + len(kw), dim, kw))
        # longest match first at the same offset
        found.sort(key=lambda t: (t[0], -(t[1] - t[0])))
        accepted: list[tuple[int, int]] = []
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for start, end, dim, kw in found:
            if dim in seen:
                continue
            if any(a_start <= start and end <= a_end for a_start, a_end in accepted):
                continue
            accepted.append((start, end))
            seen.add(dim)
            out.append((dim, kw))
        return out

    def dims_supported_by(self, metric: str) -> list[str]:
        return [d for d in self.get(metric).grain if d in KNOWN_DIMENSIONS]

    # ---- presentation --------------------------------------------------
    def catalog(self) -> list[dict[str, Any]]:
        return [
            {
                "metric": m.metric,
                "title": m.title,
                "domain": m.domain,
                "definition": m.definition,
                "unit": m.unit,
                "grain": m.grain,
                "synonyms": m.synonyms,
                "owner": m.owner,
                "version": m.version,
                "changelog": [c.model_dump() for c in m.changelog],
            }
            for m in self.all()
        ]

    def to_prompt_context(self) -> str:
        """Compact schema+metric context for an LLM prompt."""
        lines = []
        for m in self.all():
            lines.append(
                f"- {m.metric} | {m.title} | {m.definition} | dims: {', '.join(m.grain)} "
                f"| unit: {m.unit}"
            )
        return "\n".join(lines)


def load_registry(metrics_dir: str | Path | None = None) -> MetricRegistry:
    return MetricRegistry.load(metrics_dir)


def merge_metrics(metrics: Iterable[dict[str, Any]]) -> MetricRegistry:
    """Build an in-memory registry from dicts (used by tests)."""
    reg = MetricRegistry()
    for raw in metrics:
        m = MetricDef(**raw)
        reg.metrics[m.metric] = m
        reg.source_files[m.metric] = "<inline>"
    return reg
