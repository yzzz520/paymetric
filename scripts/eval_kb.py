"""Retrieval evaluation: sparse vs dense vs hybrid on the labelled KB query set.

Metrics, because "implemented RAG" is not a result:

* ``recall@k``  — share of queries whose expected chunk appears in the top k
* ``MRR``       — mean of 1/rank of the first expected chunk
* latency       — mean per-query retrieval time

A hit requires the chunk's **path** to match and a **heading substring** to match, so
retrieving the right document but the wrong section does not count. Multiple
expected entries are treated as any-of (a query can have more than one correct
source section).

Usage:
    python scripts/eval_kb.py                 # all three methods
    python scripts/eval_kb.py --backend sparse # force a backend (ablation aid)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from paymetric.config import get_settings  # noqa: E402
from paymetric.db.session import Warehouse  # noqa: E402
from paymetric.knowledge.retriever import KnowledgeRetriever, build_retriever  # noqa: E402
from paymetric.knowledge.store import KnowledgeStore  # noqa: E402

METHODS = ("sparse", "dense", "hybrid")
KS = (1, 3, 5)


def matches(chunk, expected: list[str]) -> bool:
    """path must match; heading must contain one of the expected heading fragments."""
    for entry in expected:
        if " > " in entry:
            path, heading = entry.split(" > ", 1)
        else:
            path, heading = entry, ""
        if chunk.path != path.strip():
            continue
        if not heading or heading.strip().lower() in (chunk.heading_path or "").lower():
            return True
    return False


def evaluate(retriever: KnowledgeRetriever, cases: list[dict], method: str, k_max: int = 5) -> dict:
    recalls = {k: 0 for k in KS}
    reciprocal: list[float] = []
    latencies: list[float] = []
    misses: list[dict] = []

    for case in cases:
        result = retriever.search(case["query"], k=k_max, method=method, log=False)
        latencies.append(result.latency_ms)
        rank = None
        for i, hit in enumerate(result.hits, start=1):
            if matches(hit.chunk, case["expected_chunks"]):
                rank = i
                break
        for k in KS:
            if rank is not None and rank <= k:
                recalls[k] += 1
        reciprocal.append(1.0 / rank if rank else 0.0)
        if rank is None or rank > 3:
            misses.append(
                {
                    "query": case["query"],
                    "expected": case["expected_chunks"],
                    "got": [h.chunk.ref for h in result.hits[:3]],
                }
            )

    n = max(1, len(cases))
    return {
        "method": method,
        "queries": len(cases),
        "recall@1": round(recalls[1] / n, 4),
        "recall@3": round(recalls[3] / n, 4),
        "recall@5": round(recalls[5] / n, 4),
        "mrr": round(sum(reciprocal) / n, 4),
        "avg_latency_ms": round(statistics.fmean(latencies), 2) if latencies else 0.0,
        "misses": misses,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default=None, help="force embedding backend (ollama|openai_compat|sparse)")
    ap.add_argument("--cases", default=str(ROOT / "evals" / "kb_cases.json"))
    ap.add_argument("--out", default=str(ROOT / "evals" / "results" / "kb_retrieval.json"))
    args = ap.parse_args(argv)

    st = get_settings()
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    wh = Warehouse.from_file(st.sqlite_path, settings=st)
    store = KnowledgeStore(wh)
    if store.stats()["chunks"] == 0:
        print("knowledge base is empty — run `python -m paymetric.cli kb ingest` first", file=sys.stderr)
        return 2

    retriever = build_retriever(wh, requested_backend=args.backend)
    stats = store.stats()
    backend = retriever.backend
    dim = (stats["embedding"] or {}).get("dim")

    reports = {m: evaluate(retriever, cases, m) for m in METHODS}
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "anchor": date.today().isoformat(),
        "backend": backend,
        "model": (stats["embedding"] or {}).get("model"),
        "dim": dim,
        "documents": stats["documents"],
        "chunks": stats["chunks"],
        "corpus_hash": stats["corpus_hash"],
        "degraded": (stats["embedding"] or {}).get("degraded", False),
        "methods": reports,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"backend={backend} model={payload['model']} dim={dim} "
          f"docs={stats['documents']} chunks={stats['chunks']} corpus={stats['corpus_hash']}")
    print()
    print("| 方法 | recall@1 | recall@3 | recall@5 | MRR | 平均耗时 |")
    print("|---|---|---|---|---|---|")
    for m in METHODS:
        r = reports[m]
        print(f"| {m} | {r['recall@1']*100:.2f}% | {r['recall@3']*100:.2f}% | "
              f"{r['recall@5']*100:.2f}% | {r['mrr']:.4f} | {r['avg_latency_ms']:.2f} ms |")
    print()
    for m in METHODS:
        misses = reports[m]["misses"]
        if misses:
            print(f"[{m}] 未进 top-3 的查询 {len(misses)} 条，前 2 例：")
            for miss in misses[:2]:
                print(f"  Q: {miss['query']}")
                print(f"     期望: {miss['expected'][:1]}")
                print(f"     实得: {miss['got'][:2]}")
    print(f"\njson -> {out}")
    wh.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
