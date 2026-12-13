"""Additive attribution for a metric move.

The question is always the same shape: "success rate dropped on 2026-12-09, which
dimension combination is responsible?"

A rate is a ratio of aggregates, so its change is **not** separable by simply
diffing per-segment rates — the segments also changed weight. This module uses the
exact two-term decomposition:

    ΔR = Σ_i [ w_i^cur · (r_i^cur − r_i^base) ]   ← rate effect  (the segment got worse)
       + Σ_i [ (w_i^cur − w_i^base) · r_i^base ]  ← mix effect   (traffic shifted)

with ``w_i = d_i / Σd`` and ``r_i = n_i / d_i`` (``r_i := 0`` when ``d_i = 0``, which
keeps the identity exact instead of producing NULLs). The two terms sum to the
observed delta to machine precision — ``additivity_error`` reports the residual
rather than claiming exactness.

**Ranking follows the dominant family.** A metric move is rarely "all rate" or
"all mix": after summing both families the code decides which one explains the
move and sorts contributors by that component. Ranking by the raw total is the
classic mistake — on a day where traffic composition wobbles, the biggest total
contribution can be a pure mix artefact, which sends the on-call engineer to a
healthy country. ``primary_effect`` and ``sum_rate_effect`` / ``sum_mix_effect``
are reported so the choice is auditable, and both components are always returned.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ..semantic.compiler import MetricCompiler, TimeWindow
from ..semantic.model import MetricDef


@dataclass
class Contribution:
    value: str
    cur_num: float
    cur_den: float
    base_num: float
    base_den: float
    cur_rate: float
    base_rate: float
    cur_weight: float
    base_weight: float
    rate_effect: float
    mix_effect: float
    total: float
    share: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "cur_rate": round(self.cur_rate, 6),
            "base_rate": round(self.base_rate, 6),
            "cur_weight": round(self.cur_weight, 6),
            "base_weight": round(self.base_weight, 6),
            "rate_effect": round(self.rate_effect, 6),
            "mix_effect": round(self.mix_effect, 6),
            "total": round(self.total, 6),
            "share": round(self.share, 6),
            "cur_num": self.cur_num,
            "cur_den": self.cur_den,
            "base_num": self.base_num,
            "base_den": self.base_den,
        }


@dataclass
class AttributionResult:
    metric: str
    dims: list[str]
    window: TimeWindow
    baseline: TimeWindow
    cur_value: float | None
    base_value: float | None
    delta: float | None
    contributions: list[Contribution] = field(default_factory=list)
    additivity_error: float = 0.0
    insight: str = ""
    sum_rate_effect: float = 0.0
    sum_mix_effect: float = 0.0
    primary_effect: str = "rate"   # which family explains the move

    @property
    def top(self) -> Contribution | None:
        return self.contributions[0] if self.contributions else None

    def ranking_value(self, c: Contribution) -> float:
        return c.rate_effect if self.primary_effect == "rate" else c.mix_effect

    def top_values(self, k: int = 1) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for c in self.contributions[:k]:
            out.append(dict(zip(self.dims, c.value.split(" | "))))
        return out

    def as_dict(self, top_k: int = 8) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "dims": list(self.dims),
            "window": self.window.as_dict(),
            "baseline_window": self.baseline.as_dict(),
            "cur_value": None if self.cur_value is None else round(self.cur_value, 6),
            "base_value": None if self.base_value is None else round(self.base_value, 6),
            "delta": None if self.delta is None else round(self.delta, 6),
            "additivity_error": self.additivity_error,
            "primary_effect": self.primary_effect,
            "sum_rate_effect": round(self.sum_rate_effect, 6),
            "sum_mix_effect": round(self.sum_mix_effect, 6),
            "insight": self.insight,
            "contributions": [c.as_dict() for c in self.contributions[:top_k]],
        }


def _key(row: tuple, n_dims: int) -> str:
    return " | ".join(str(row[i]) for i in range(n_dims))


def attribute(
    warehouse: Any,
    metric: MetricDef,
    day: str | date,
    dims: list[str],
    baseline_days: int = 7,
    compiler: MetricCompiler | None = None,
    top_k: int = 8,
) -> AttributionResult:
    """Decompose the metric change on ``day`` vs the previous ``baseline_days``."""
    d = date.fromisoformat(str(day)[:10])
    cur_window = TimeWindow.of(d, d)
    base_window = TimeWindow.of(d - timedelta(days=baseline_days), d - timedelta(days=1))
    comp = compiler or MetricCompiler()

    def fetch(window: TimeWindow) -> dict[str, tuple[float, float]]:
        c = comp.compile_components(metric, dims, window)
        rows = warehouse.query(c.sql, {"p_start": window.start, "p_end": window.end}).rows
        return {_key(r, len(dims)): (float(r[len(dims)] or 0.0), float(r[len(dims) + 1] or 0.0)) for r in rows}

    cur = fetch(cur_window)
    base = fetch(base_window)

    tot_cur_den = sum(v[1] for v in cur.values())
    tot_base_den = sum(v[1] for v in base.values())
    cur_value = (sum(v[0] for v in cur.values()) / tot_cur_den) if tot_cur_den else None
    base_value = (sum(v[0] for v in base.values()) / tot_base_den) if tot_base_den else None
    delta = None if (cur_value is None or base_value is None) else cur_value - base_value

    keys = sorted(set(cur) | set(base))
    contribs: list[Contribution] = []
    for k in keys:
        cn, cd = cur.get(k, (0.0, 0.0))
        bn, bd = base.get(k, (0.0, 0.0))
        r_c = cn / cd if cd else 0.0
        r_b = bn / bd if bd else 0.0
        w_c = cd / tot_cur_den if tot_cur_den else 0.0
        w_b = bd / tot_base_den if tot_base_den else 0.0
        rate_effect = w_c * (r_c - r_b)
        mix_effect = (w_c - w_b) * r_b
        contribs.append(
            Contribution(
                value=k,
                cur_num=cn, cur_den=cd, base_num=bn, base_den=bd,
                cur_rate=r_c, base_rate=r_b,
                cur_weight=w_c, base_weight=w_b,
                rate_effect=rate_effect, mix_effect=mix_effect,
                total=rate_effect + mix_effect,
                share=0.0,
            )
        )

    total_abs = sum(abs(c.total) for c in contribs) or 1.0
    for c in contribs:
        c.share = abs(c.total) / total_abs

    sum_rate = sum(c.rate_effect for c in contribs)
    sum_mix = sum(c.mix_effect for c in contribs)
    primary = "rate" if abs(sum_rate) >= abs(sum_mix) else "mix"
    # rank by the family that actually explains the move, then by raw magnitude
    contribs.sort(
        key=lambda c: (
            -abs(c.rate_effect if primary == "rate" else c.mix_effect),
            -abs(c.total),
        )
    )

    sum_total = sum(c.total for c in contribs)
    additivity_error = abs(sum_total - (delta or 0.0)) if delta is not None else 0.0

    result = AttributionResult(
        metric=metric.metric,
        dims=dims,
        window=cur_window,
        baseline=base_window,
        cur_value=cur_value,
        base_value=base_value,
        delta=delta,
        contributions=contribs,
        additivity_error=additivity_error,
        sum_rate_effect=sum_rate,
        sum_mix_effect=sum_mix,
        primary_effect=primary,
    )
    result.insight = _insight(result)
    return result


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v*100:.2f}%"


def _fmt_dim(dims: list[str], value: str) -> str:
    parts = value.split(" | ")
    return " / ".join(f"{d}={p}" for d, p in zip(dims, parts))


def _insight(res: AttributionResult) -> str:
    if res.delta is None or not res.contributions:
        return f"{res.metric}: 数据不足，无法分解（当期或基期无数据）"
    direction = "下降" if res.delta < 0 else "上升"
    head = (
        f"{res.metric} 在 {res.window.start} 为 {_pct(res.cur_value)}，"
        f"基期（{res.baseline.start}~{res.baseline.end}）为 {_pct(res.base_value)}，"
        f"{direction} {abs(res.delta)*100:.2f} 个百分点。"
    )
    family = (
        f"本次变动以 rate 效应为主（Σrate={res.sum_rate_effect*100:+.2f}pt，"
        f"Σmix={res.sum_mix_effect*100:+.2f}pt），即各维度组合自身表现变化。"
        if res.primary_effect == "rate"
        else f"本次变动以 mix 效应为主（Σmix={res.sum_mix_effect*100:+.2f}pt，"
        f"Σrate={res.sum_rate_effect*100:+.2f}pt），即流量结构发生变化。"
    )
    top = res.contributions[:3]
    body_parts = []
    for c in top:
        body_parts.append(
            f"{_fmt_dim(res.dims, c.value)} 贡献 {c.total*100:+.2f}pt"
            f"（自身 {_pct(c.cur_rate)} vs {_pct(c.base_rate)}，"
            f"量占 {c.cur_weight*100:.1f}% vs {c.base_weight*100:.1f}%；"
            f"rate效应 {c.rate_effect*100:+.2f}pt / mix效应 {c.mix_effect*100:+.2f}pt）"
        )
    body = "主因：" + "；".join(body_parts) + "。"
    lead = res.contributions[0]
    kind = "自身表现恶化" if res.primary_effect == "rate" else "流量结构变化"
    tail = f"首要因素指向 {_fmt_dim(res.dims, lead.value)}，性质为{kind}。"
    return f"{head}{family}{body}{tail}"


def scan_dimension_sets(
    warehouse: Any,
    metric: MetricDef,
    day: str | date,
    candidate_dims: list[list[str]],
    baseline_days: int = 7,
    compiler: MetricCompiler | None = None,
) -> list[AttributionResult]:
    """Run the decomposition for several dimension sets, strongest localisation first."""
    out = [attribute(warehouse, metric, day, dims, baseline_days, compiler) for dims in candidate_dims]
    out.sort(
        key=lambda r: -(
            abs(r.ranking_value(r.contributions[0])) if r.contributions else 0.0
        )
    )
    return out


def verify_injection(
    warehouse: Any,
    metric: MetricDef,
    day: str | date,
    dims: list[str],
    injected: dict[str, str],
    baseline_days: int = 7,
    compiler: MetricCompiler | None = None,
) -> dict[str, Any]:
    """Falsifiable check: is the injected combination the top contribution?"""
    res = attribute(warehouse, metric, day, dims, baseline_days, compiler)
    top = res.top_values(1)
    top_combo = top[0] if top else {}
    hit = all(str(top_combo.get(k)) == str(v) for k, v in injected.items())
    return {
        "hit": hit,
        "injected": dict(injected),
        "top1": top_combo,
        "top3": res.top_values(3),
        "delta": res.delta,
        "top_contribution": res.contributions[0].as_dict() if res.contributions else None,
        "insight": res.insight,
        "additivity_error": res.additivity_error,
    }
