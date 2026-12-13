"""The "unenumerable vocabulary" subset: 12 questions, four arms, one number each.

Why this subset exists: the 63-case set is **saturated** for arm C, so it cannot say
whether retrieval helps. These questions are phrased the way a colleague actually
talks — no schema column names, no curated synonyms — and each one is answerable
only if the system can connect the phrasing to a **column value**.

Arms (all run through the same compiler, validator and comparator):

    D-static    curated VOCABULARY only        (no retrieval)
    D-sparse    curated + retrieval-derived    (TF-IDF char-2gram)
    D-dense     curated + retrieval-derived    (nomic-embed-text 768d)
    D-hybrid    curated + retrieval-derived    (RRF)

Reported as **EX / 12 per arm**. Kept separate from `text2sql_cases.json` on purpose:
merging them would dilute the 63-case statistics and invite "you padded the set".

Usage:
    python scripts/eval_kb_hard.py            # build cases if absent, then run 4 arms
    python scripts/eval_kb_hard.py --rebuild  # regenerate the JSON from this file
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

CASES_PATH = ROOT / "evals" / "kb_hard_cases.json"

# ---------------------------------------------------------------------------
# golden SQL — hand written, same exclusion rules as metrics/*.yaml, no compiler
# ---------------------------------------------------------------------------
SUCCESS = "SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END)"
NUM = {
    "pay_success_rate": SUCCESS,
    "auth_pass_rate": (
        "SUM(CASE WHEN fail_reason IS NULL OR fail_reason NOT IN "
        "('AUTH_DECLINED', 'DO_NOT_HONOR', '3DS_FAILED') THEN 1 ELSE 0 END)"
    ),
    "chargeback_rate": "SUM(is_chargeback)",
    "channel_cost_rate": "SUM(cost_usd)",
}
DEN = {
    "pay_success_rate": "COUNT(*)",
    "auth_pass_rate": "COUNT(*)",
    "chargeback_rate": SUCCESS,
    "channel_cost_rate": "SUM(amount_usd)",
}
EXCL = {
    "pay_success_rate": ["is_internal = 1", "merchant_id LIKE 'TEST%'"],
    "auth_pass_rate": ["is_internal = 1"],
    "chargeback_rate": ["is_internal = 1", "channel <> 'card'"],
    "channel_cost_rate": ["status = 'PENDING'", "amount_usd <= 0"],
}


def scalar(metric: str, extra: list[str]) -> str:
    value = f"CAST(({NUM[metric]}) AS REAL) / NULLIF(({DEN[metric]}), 0)"
    clauses = ["event_date BETWEEN :p_start AND :p_end"]
    clauses += [f"NOT ({e})" for e in EXCL[metric]]
    clauses += list(extra)
    return f"SELECT {value} AS value FROM v_sem_payment WHERE {' AND '.join(clauses)}"


HINT = "（用 0-1 之间的小数表示，不用百分比）"
W = {"kind": "last_n", "n": 7}

# (id, question, intent, filters, metric)
SPEC: list[tuple[str, str, str, list[str], str]] = [
    # -- 1. 同义改写：不含词表里的词 ---------------------------------------
    ("h01", "巴西的即时支付成功率是多少",
     "corpus 说 Pix 是即时支付系统；词表里没有「即时支付」", ["country = 'BR'", "channel = 'local_wallet'"],
     "pay_success_rate"),
    ("h02", "巴西央行主导的支付方式成功率",
     "同上，换一种说法（央行主导）", ["country = 'BR'", "channel = 'local_wallet'"],
     "pay_success_rate"),
    # -- 2. 跨语言 ---------------------------------------------------------
    ("h03", "Brazil Pix success rate last 7 days",
     "英文；pix 与 Brazil 都在词表里 → 静态字典也应命中", ["country = 'BR'", "channel = 'local_wallet'"],
     "pay_success_rate"),
    ("h04", "IN UPI auth pass rate last 7 days",
     "英文；upi 在词表，IN 不在（只有「印度/india」） → 需要额外一步", ["country = 'IN'", "channel = 'local_wallet'"],
     "auth_pass_rate"),
    # -- 3. 组合条件 -------------------------------------------------------
    ("h05", "巴西即时支付且金额十美元以下的成功率",
     "两个条件：渠道同义改写 + 金额口语（非 <10 字面）",
     ["country = 'BR'", "channel = 'local_wallet'", "amount_bucket = '<10'"], "pay_success_rate"),
    ("h06", "印度卡交易的分期拒付率",
     "「分期」是词表别名（→card），印度在词表 → 静态字典应命中",
     ["country = 'IN'"], "chargeback_rate"),
    # -- 4. 多跳（先解析术语再映射） ---------------------------------------
    ("h07", "那个印度国民支付系统的成功率",
     "语料里没有「国民支付系统」这一说法 → 预期四臂全失败",
     ["country = 'IN'", "channel = 'local_wallet'"], "pay_success_rate"),
    ("h08", "巴西那个实时到账的支付方式成功率",
     "语料只有「结算接近实时」，没有「实时到账」逐字串",
     ["country = 'BR'", "channel = 'local_wallet'"], "pay_success_rate"),
    # -- 5. 指标别名（不在 metric synonyms 里） ----------------------------
    ("h09", "最近7天成交率是多少",
     "「成交率」不在 synonyms → planner 无法定位指标",
     [], "pay_success_rate"),
    ("h10", "上周的过单率",
     "「过单率」不在 synonyms，且「上周」时间解析独立", [], "pay_success_rate"),
    # -- 6. 口语省略 -------------------------------------------------------
    ("h11", "上周 Pix 咋样",
     "口语；无线索词确定指标（只有渠道）", ["channel = 'local_wallet'"], "pay_success_rate"),
    ("h12", "巴西钱包那边成功率咋样",
     "口语但含「钱包」「巴西」「成功率」→ 静态字典应命中",
     ["country = 'BR'", "channel = 'local_wallet'"], "pay_success_rate"),
]


def build() -> dict:
    cases = []
    for cid, question, intent, filters, metric in SPEC:
        window = {"kind": "last_week"} if cid == "h10" else dict(W)
        cases.append(
            {
                "id": cid,
                "question": f"{question}{HINT}",
                "type": "kb_hard",
                "difficulty": "hard",
                "intent": intent,
                "expected_metric": metric,
                "expected_dims": [],
                "expected_scale": "ratio",
                "window": window,
                "granularity": None,
                "expect": "answer",
                "filters": filters,
                "golden_sql": scalar(metric, filters),
            }
        )
    return {
        "meta": {
            "version": 1,
            "count": len(cases),
            "scope": "词表不可枚举的 12 题，独立成表，不并入 text2sql_cases.json",
            "arms": ["D-static", "D-sparse", "D-dense", "D-hybrid"],
            "grading": "result-set equivalence (strict), same comparator as the 63-case set",
            "note": "期望为「四臂都可能失败」的题也在内；逐题结论见表，不做事后剔除",
        },
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args(argv)

    if args.rebuild or not CASES_PATH.exists():
        payload = build()
        CASES_PATH.parent.mkdir(parents=True, exist_ok=True)
        CASES_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"wrote {CASES_PATH} ({payload['meta']['count']} cases)")

    from paymetric.config import get_settings
    from paymetric.db.session import Warehouse
    from paymetric.nl2sql.ablation import AblationRunner
    from paymetric.nl2sql.llm import build_client
    from paymetric.semantic import load_registry

    st = get_settings()
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    wh = Warehouse.from_file(st.sqlite_path, settings=st)
    registry = load_registry()

    configs = [
        ("D-static", "static", "static"),
        ("D-sparse", "kb", "sparse"),
        ("D-dense", "kb", "dense"),
        ("D-hybrid", "kb", "hybrid"),
    ]
    results: dict[str, list] = {}
    meta: dict[str, dict] = {}
    for label, vocab, method in configs:
        settings = st.model_copy(update={"vocab_source": vocab, "rag_method": method})
        runner = AblationRunner(wh, registry, CASES_PATH, None, settings, build_client(st))
        res = runner.run_arm("D", cases)
        results[label] = res.outcomes
        meta[label] = {"vocab_source": vocab, "method": method, "passed": res.passed,
                       "total": res.total, "ex": round(res.ex, 4)}

    print()
    print("| 题号 | 意图 | " + " | ".join(meta) + " |")
    print("|---|---|" + "---|" * len(meta))
    for i, case in enumerate(cases):
        cells = ["✅" if results[k][i].passed else "—" for k in meta]
        print(f"| {case['id']} | {case['intent']} | " + " | ".join(cells) + " |")
    print()
    print("| 臂 | 值映射来源 | 检索 | 通过 | EX |")
    print("|---|---|---|---|---|")
    for label, info in meta.items():
        print(f"| {label} | {info['vocab_source']} | {info['method']} | "
              f"{info['passed']}/{info['total']} | {info['ex']*100:.2f}% |")

    out = ROOT / "evals" / "results" / "kb_hard.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "backend": {"embedding": "ollama/nomic-embed-text/768"},
                "cases": [c["id"] for c in cases],
                "arms": meta,
                "per_case": {
                    k: [{"id": c["id"], "passed": o.passed, "status": o.status,
                         "failure_kind": o.failure_kind, "detail": o.detail}
                        for c, o in zip(cases, results[k])]
                    for k in meta
                },
            },
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    print(f"\njson -> {out}")
    wh.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
