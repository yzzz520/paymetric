"""Command line entry point.

``python -m paymetric.cli demo`` is the single command a reviewer runs: generate
events (with injected faults) -> build every warehouse layer -> execute all eight
metrics -> run the Text-to-SQL evaluation -> verify attribution against the fault
that was injected. Every number it prints is measured in that process.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Sequence

from .config import Settings, get_settings
from .db.session import Warehouse, sqlite_version
from .events import DefectConfig, build_dataset, load_dataset
from .events.defects import ChannelDrop
from .events.generator import GeneratorConfig, PaymentEventGenerator
from .insight.attribution import attribute, verify_injection
from .lineage.graph import build_graph
from .nl2sql.evaluator import Evaluator, render_markdown
from .nl2sql.executor import NLQueryEngine, detect_anchor
from .semantic.compiler import MetricCompiler, TimeWindow
from .semantic.registry import load_registry

DEFAULT_DEFECTS = DefectConfig(
    channel_drop=ChannelDrop(
        country="BR",
        channel="card",
        start_date="2026-12-11",
        end_date="2026-12-11",
        drop_points=0.20,
    ),
    duplicate_rate=0.03,
    out_of_order_rate=0.30,
    dirty_rate=0.02,
    late_rate=0.05,
)


# ---------------------------------------------------------------------------
# console helpers
# ---------------------------------------------------------------------------

def _utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - non-reconfigurable stream (pytest capture)
            pass


def rule(char: str = "-", n: int = 78) -> str:
    return char * n


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]], aligns: Sequence[str] | None = None) -> str:
    cols = len(headers)
    widths = [len(str(h)) for h in headers]
    for r in rows:
        for i in range(cols):
            widths[i] = max(widths[i], len(str(r[i])))
    aligns = aligns or ["l"] * cols

    def fmt(v: Any, i: int) -> str:
        text = str(v)
        if aligns[i] == "r":
            return text.rjust(widths[i])
        if aligns[i] == "c":
            return text.center(widths[i])
        return text.ljust(widths[i])

    out = [" | ".join(fmt(h, i) for i, h in enumerate(headers))]
    out.append("-+-".join("-" * w for w in widths))
    for r in rows:
        out.append(" | ".join(fmt(r[i] if i < len(r) else "", i) for i in range(cols)))
    return "\n".join(out)


def _fmt_value(v: Any, unit: str) -> str:
    if v is None:
        return "NULL"
    if unit == "ratio":
        return f"{float(v)*100:.4f}%"
    if unit == "ms":
        return f"{float(v):.0f} ms"
    if unit == "usd":
        return f"${float(v):,.4f}"
    return f"{float(v):,.4f}"


# ---------------------------------------------------------------------------
# pipeline
# ---------------------------------------------------------------------------

def prepare_warehouse(
    settings: Settings,
    n_events: int = 20_000,
    days: int = 14,
    seed: int = 20261211,
    defects: DefectConfig | None = None,
    db_path: Path | None = None,
    verbose: bool = True,
) -> dict[str, Any]:
    """Generate -> land -> build. Returns a report with measured numbers."""
    path = Path(db_path or settings.sqlite_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()

    t0 = time.perf_counter()
    ds, defect_report = build_dataset(
        n_attempts=n_events, days=days, seed=seed, defects=defects or DEFAULT_DEFECTS
    )
    gen_s = time.perf_counter() - t0

    wh = Warehouse.from_file(path, settings=settings)
    wh.build(reset=False)  # 00..50 create empty shells
    loaded = load_dataset(wh, ds)
    build = wh.build(reset=False)  # populate marts from the landed data

    counts = wh.table_counts()
    late = wh.scalar("SELECT SUM(is_late) FROM dwd_payment_attempt") or 0
    rejected = wh.scalar("SELECT COUNT(*) FROM dwd_payment_rejected") or 0
    unique_attempts = wh.scalar("SELECT COUNT(DISTINCT attempt_id) FROM ods_payment_event") or 0
    dups_removed = loaded["ods_payment_event"] - counts.get("dwd_payment_attempt", 0) - rejected

    report = {
        "attempts_requested": n_events,
        "rows_emitted": ds.n_payments,
        "unique_attempts": int(unique_attempts),
        "elapsed_ms": round(gen_s * 1000, 2),
        "rows_per_sec": round(ds.n_payments / gen_s, 1) if gen_s > 0 else None,
        "defects": defect_report.as_dict(),
        "loaded": loaded,
        "warehouse_build": build.as_dict(),
        "layer_rows": counts,
        "late_events": int(late),
        "rejected_events": int(rejected),
        "duplicates_removed": int(dups_removed),
        "db_path": str(path),
        "db_bytes": path.stat().st_size if path.exists() else 0,
        "sqlite_version": sqlite_version(),
        "start_date": ds.start_date,
        "end_date": ds.end_date,
    }
    if verbose:
        print(f"  attempts requested : {n_events:,}   rows emitted (含重复投递): {ds.n_payments:,}")
        print(f"  generation         : {gen_s*1000:.0f} ms  ({report['rows_per_sec']:,} rows/s)")
        print(f"  defects            : {json.dumps(report['defects']['stats'], ensure_ascii=False)}")
        print(f"  warehouse build    : {build.elapsed_ms:.0f} ms / {build.statements} statements")
        print(f"  duplicates removed : {report['duplicates_removed']:,}   "
              f"rejected(dirty): {report['rejected_events']:,}   late flagged: {report['late_events']:,}")
        rows = [[k, f"{v:,}"] for k, v in counts.items()]
        print(table(["table/view", "rows"], rows, ["l", "r"]))
    wh.close()
    return report


def metric_report(
    settings: Settings,
    db_path: Path | None = None,
    day: str | None = None,
    window_days: int = 7,
    verbose: bool = True,
) -> dict[str, Any]:
    wh = Warehouse.from_file(db_path or settings.sqlite_path, settings=settings)
    registry = load_registry(settings.metrics_dir)
    anchor = detect_anchor(wh)
    end = date.fromisoformat(day) if day else anchor
    start = end - timedelta(days=window_days - 1)
    window = TimeWindow.of(start, end)
    compiler = MetricCompiler()
    out_rows: list[list[Any]] = []
    detail: dict[str, Any] = {}
    for m in registry.all():
        compiled = compiler.compile(m, dims=[], window=window)
        qr = wh.query(compiled.sql, compiled.params)
        value = qr.rows[0][0] if qr.rows else None
        out_rows.append([m.metric, m.title, _fmt_value(value, m.unit), compiled.sql_chars, m.version])
        detail[m.metric] = {
            "value": value,
            "sql_chars": compiled.sql_chars,
            "sql": compiled.sql,
            "rows": qr.row_count,
        }
    if verbose:
        print(f"  window: {window.start} ~ {window.end}")
        print(table(["metric", "title", "value", "SQL chars", "ver"], out_rows, ["l", "l", "r", "r", "r"]))
    wh.close()
    return {"window": window.as_dict(), "metrics": detail}


def lineage_report(settings: Settings, verbose: bool = True) -> dict[str, Any]:
    registry = load_registry(settings.metrics_dir)
    graph = build_graph(str(settings.warehouse_dir), metrics=registry.all())
    stats = graph.stats()
    if verbose:
        print(table(["metric", "value"], [[k, v] for k, v in stats.items()], ["l", "r"]))
    return {"stats": stats, "graph": graph.to_dict()}


def eval_report(settings: Settings, db_path: Path | None = None, case_limit: int | None = None,
                verbose: bool = True) -> dict[str, Any]:
    wh = Warehouse.from_file(db_path or settings.sqlite_path, settings=settings)
    registry = load_registry(settings.metrics_dir)
    ev = Evaluator(wh, registry, settings.evals_path)
    if case_limit:
        ev.cases = ev.cases[:case_limit]
    report = ev.compare()
    markdown = render_markdown(report)
    if verbose:
        print(markdown)
        fails = report["semantic"]["failures"]
        if fails:
            print()
            print(f"  语义层失败用例（{len(fails)}）:")
            for f in fails[:10]:
                print(f"   - {f['id']} [{f['type']}] {f['question']}: {f['detail']}")
    wh.close()
    report["markdown"] = markdown
    return report


def attribution_report(
    settings: Settings,
    db_path: Path | None = None,
    metric: str = "pay_success_rate",
    day: str | None = None,
    dims: Sequence[str] = ("country", "channel"),
    verbose: bool = True,
) -> dict[str, Any]:
    wh = Warehouse.from_file(db_path or settings.sqlite_path, settings=settings)
    registry = load_registry(settings.metrics_dir)
    m = registry.get(metric)
    anchor = detect_anchor(wh)
    target = day or anchor.isoformat()
    res = attribute(wh, m, target, list(dims), baseline_days=7)
    payload = res.as_dict()
    if verbose:
        print(f"  metric={metric} date={target} dims={list(dims)}")
        print(f"  当前 {payload['cur_value']}  基期 {payload['base_value']}  delta {payload['delta']}")
        rows = [
            [c["value"], f"{c['cur_rate']*100:.2f}%", f"{c['base_rate']*100:.2f}%",
             f"{c['rate_effect']*100:+.2f}", f"{c['mix_effect']*100:+.2f}",
             f"{c['total']*100:+.2f}", f"{c['share']*100:.1f}%"]
            for c in payload["contributions"]
        ]
        print(table(
            ["dimension", "cur rate", "base rate", "rate eff(pt)", "mix eff(pt)", "total(pt)", "share"],
            rows, ["l", "r", "r", "r", "r", "r", "r"],
        ))
        print(f"  加性误差(additivity_error) = {payload['additivity_error']:.3e}")
        print(f"  洞察: {payload['insight']}")
    wh.close()
    return payload


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_gen(args: argparse.Namespace, settings: Settings) -> int:
    gen = PaymentEventGenerator(
        GeneratorConfig(n_attempts=args.events, days=args.days, seed=args.seed)
    )
    ds = gen.generate()
    print(f"generated {len(ds.payments):,} payments, {len(ds.refunds):,} refunds, "
          f"{len(ds.chargebacks):,} chargebacks, {len(ds.recon):,} recon rows")
    if args.out:
        out = Path(args.out)
        out.write_text(json.dumps(ds.payments[:200], ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"sample written to {out}")
    return 0


def cmd_build(args: argparse.Namespace, settings: Settings) -> int:
    print("== 1. 生成事件 + 注入缺陷 ==")
    prepare_warehouse(
        settings, n_events=args.events, days=args.days, seed=args.seed,
        defects=DEFAULT_DEFECTS if not args.clean else DefectConfig(),
    )
    print("== 2. 指标执行 ==")
    metric_report(settings, day=args.day)
    return 0


def cmd_metrics(args: argparse.Namespace, settings: Settings) -> int:
    metric_report(settings, day=args.day, window_days=args.window)
    return 0


def cmd_lineage(args: argparse.Namespace, settings: Settings) -> int:
    if args.node:
        registry = load_registry(settings.metrics_dir)
        graph = build_graph(str(settings.warehouse_dir), metrics=registry.all())
        payload = graph.resolve(args.node)
        payload["affected_metrics"] = graph.affected_metrics(args.node)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    lineage_report(settings)
    return 0


def cmd_ask(args: argparse.Namespace, settings: Settings) -> int:
    wh = Warehouse.from_file(settings.sqlite_path, settings=settings)
    registry = load_registry(settings.metrics_dir)
    engine = NLQueryEngine(wh, registry)
    res = engine.ask(args.question)
    payload = res.as_dict()
    print(json.dumps({k: v for k, v in payload.items()}, ensure_ascii=False, indent=2, default=str))
    wh.close()
    return 0 if res.status == "ok" else 2


def cmd_attribution(args: argparse.Namespace, settings: Settings) -> int:
    attribution_report(
        settings, metric=args.metric, day=args.day, dims=args.dims.split(",") if args.dims else ("country", "channel")
    )
    return 0


def cmd_eval(args: argparse.Namespace, settings: Settings) -> int:
    report = eval_report(settings, case_limit=args.limit)
    if args.json:
        print(json.dumps({k: v for k, v in report.items() if k != "markdown"}, ensure_ascii=False, indent=2))
    return 0


def cmd_ablation(args: argparse.Namespace, settings: Settings) -> int:
    """Three-arm Text-to-SQL ablation against a real LLM endpoint."""
    from .nl2sql.ablation import AblationRunner, render_ablation_markdown
    from .nl2sql.llm import build_client

    wh = Warehouse.from_file(settings.sqlite_path, settings=settings)
    registry = load_registry(settings.metrics_dir)
    client = build_client(settings, min_interval_s=args.interval)
    if not client.available:
        print("error: no LLM API key configured (PAYMETRIC_OPENAI_API_KEY)", file=sys.stderr)
        print("hint: copy .env.example to .env and fill the key, or run `paymetric eval` "
              "for the offline template path", file=sys.stderr)
        wh.close()
        return 2

    if args.vocab_source:
        settings = settings.model_copy(update={"vocab_source": args.vocab_source})
    arms = tuple(a.strip().upper() for a in args.arms.split(",") if a.strip())
    runner = AblationRunner(
        warehouse=wh, registry=registry, cases_path=settings.evals_path,
        anchor=date.fromisoformat(args.anchor) if args.anchor else None,
        settings=settings, client=client,
    )
    cases = runner.cases
    if args.sample:
        stride = max(1, len(cases) // args.sample)
        cases = cases[::stride][: args.sample]
    if args.limit:
        cases = cases[: args.limit]

    print(f"ablation: {len(cases)} cases x arms {','.join(arms)}  model={client.model} "
          f"base_url={client.base_url}")
    report = runner.run(arms=arms, cases=cases)
    markdown = render_ablation_markdown(report)

    out_json = Path(args.out)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    if args.markdown:
        md_path = Path(args.markdown)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(markdown, encoding="utf-8")

    print()
    print(markdown)
    print()
    print(f"json  -> {out_json}")
    if args.markdown:
        print(f"table -> {args.markdown}")
    print(f"total calls={client.usage.calls} tokens={client.usage.total_tokens:,} "
          f"rate_limited={client.usage.rate_limited}")
    wh.close()
    return 0


def cmd_kb(args: argparse.Namespace, settings: Settings) -> int:
    """Knowledge base: ingest / stats / search."""
    from .knowledge.ingest import ingest_corpus
    from .knowledge.retriever import build_retriever
    from .knowledge.store import KnowledgeStore

    wh = Warehouse.from_file(settings.sqlite_path, settings=settings)
    action = args.kb_command

    if action == "ingest":
        report = ingest_corpus(
            wh, settings.kb_dir, backend=args.backend, fresh=not args.keep, settings=settings
        )
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=1))
        print(f"\ningested {report.documents} docs / {report.chunks} chunks "
              f"backend={report.backend} model={report.model} dim={report.dim}")
        wh.close()
        return 0

    if action == "stats":
        stats = KnowledgeStore(wh).stats()
        stats["corpus_dir"] = str(settings.kb_dir)
        stats["method_default"] = settings.rag_method
        print(json.dumps(stats, ensure_ascii=False, indent=1))
        wh.close()
        return 0

    # search
    retriever = build_retriever(wh, requested_backend=args.backend, top_k=args.k)
    if not retriever.chunks:
        print("knowledge base is empty — run `python -m paymetric.cli kb ingest`", file=sys.stderr)
        wh.close()
        return 2
    result = retriever.search(args.query, k=args.k, method=args.method or settings.rag_method)
    print(f"backend={retriever.backend} method={result.method} "
          f"latency={result.latency_ms:.1f} ms degraded={result.degraded}")
    rows = [
        [h.rank, f"{h.score:.4f}", h.chunk.path, h.chunk.heading_path[:44]]
        for h in result.hits
    ]
    print(table(["rank", "score", "doc", "heading"], rows, ["r", "r", "l", "l"]))
    if args.show_text and result.hits:
        top = result.hits[0]
        print(f"\n--- {top.chunk.ref} ---\n{top.chunk.text}")
    wh.close()
    return 0


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    from .api.app import create_app

    create_app()
    uvicorn.run("paymetric.api.app:_APP", host=args.host, port=args.port, reload=False)
    return 0


def cmd_mcp(args: argparse.Namespace, settings: Settings) -> int:
    from .mcp.server import PaymetricMCP

    wh = Warehouse.from_file(settings.sqlite_path, settings=settings)
    PaymetricMCP(wh, load_registry(settings.metrics_dir)).serve()
    return 0


def cmd_demo(args: argparse.Namespace, settings: Settings) -> int:
    t_all = time.perf_counter()
    print(rule("="))
    print("paymetric · demo  (generate -> build -> metrics -> text2sql eval -> attribution)")
    print(rule("="))

    print("\n== 1. 生成支付事件 + 注入缺陷 ==")
    build = prepare_warehouse(
        settings, n_events=args.events, days=args.days, seed=args.seed, defects=DEFAULT_DEFECTS
    )

    print("\n== 2. 指标语义层：8 个指标真实执行 ==")
    metrics = metric_report(settings)

    print("\n== 3. 血缘（表级 + 列级） ==")
    lineage = lineage_report(settings)

    print("\n== 4. Text-to-SQL 评测：语义层 vs baseline ==")
    ev = eval_report(settings, case_limit=args.case_limit)

    print("\n== 5. 归因：注入的渠道成功率下跌能否被定位 ==")
    anchor = date.fromisoformat(build["end_date"])
    injected = build["defects"]["injected_combo"]
    target_day = args.day or anchor.isoformat()
    att = attribution_report(settings, day=target_day, dims=["country", "channel"])
    wh = Warehouse.from_file(settings.sqlite_path, settings=settings)
    registry = load_registry(settings.metrics_dir)
    verdict = verify_injection(
        wh, registry.get("pay_success_rate"), target_day,
        ["country", "channel"], {"country": injected["country"], "channel": injected["channel"]},
    )
    wh.close()
    print(f"\n  注入组合 {injected['country']}/{injected['channel']} 窗口 "
          f"{injected['start_date']}~{injected['end_date']} flipped={injected['flipped']}")
    print(f"  归因 Top-1 = {verdict['top1']}  ->  {'命中' if verdict['hit'] else '未命中'}")
    print(f"  Top-3 = {verdict['top3']}")

    total_s = time.perf_counter() - t_all
    print("\n" + rule("="))
    print("summary")
    print(rule("="))
    summary = [
        ["rows emitted", f"{build['rows_emitted']:,}", f"{build['unique_attempts']:,} unique attempts"],
        ["generation", f"{build['elapsed_ms']:.0f} ms", f"{build['rows_per_sec']:,} rows/s"],
        ["warehouse build", f"{build['warehouse_build']['elapsed_ms']:.0f} ms",
         f"{build['warehouse_build']['statements']} statements"],
        ["dwd rows", f"{build['layer_rows']['dwd_payment_attempt']:,}", "after dedupe"],
        ["duplicates removed", f"{build['duplicates_removed']:,}", ""],
        ["rejected (dirty)", f"{build['rejected_events']:,}", ""],
        ["late flagged", f"{build['late_events']:,}", ""],
        ["lineage column edges", f"{lineage['stats']['column_edges']:,}", f"{lineage['stats']['tables']} tables"],
        ["text2sql EX (semantic)", f"{ev['semantic']['ex']*100:.2f}%", f"{ev['semantic']['passed']}/{ev['semantic']['total']}"],
        ["text2sql EX (baseline)", f"{ev['baseline']['ex']*100:.2f}%", f"{ev['baseline']['passed']}/{ev['baseline']['total']}"],
        ["attribution top-1", "命中" if verdict["hit"] else "未命中", str(verdict["top1"])],
        ["total elapsed", f"{total_s*1000:.0f} ms", ""],
    ]
    print(table(["item", "value", "note"], summary, ["l", "r", "l"]))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "build": build,
            "metrics": metrics,
            "lineage": lineage["stats"],
            "eval": {k: v for k, v in ev.items() if k != "markdown"},
            "attribution": {"result": att, "verification": verdict},
        }
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"\nfull report written to {out}")
    return 0


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="paymetric", description="跨境支付数仓 / 指标语义层 / NL 取数")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--events", type=int, default=20_000, help="number of payment attempts")
        sp.add_argument("--days", type=int, default=14, help="number of business days")
        sp.add_argument("--seed", type=int, default=20261211)

    sp = sub.add_parser("gen", help="generate events only")
    common(sp)
    sp.add_argument("--out", default=None)
    sp.set_defaults(func=cmd_gen)

    sp = sub.add_parser("build", help="generate + build warehouse + run metrics")
    common(sp)
    sp.add_argument("--day", default=None)
    sp.add_argument("--clean", action="store_true", help="disable defect injection")
    sp.set_defaults(func=cmd_build)

    sp = sub.add_parser("metrics", help="execute all metrics")
    sp.add_argument("--day", default=None)
    sp.add_argument("--window", type=int, default=7)
    sp.set_defaults(func=cmd_metrics)

    sp = sub.add_parser("lineage", help="lineage graph stats or one node")
    sp.add_argument("--node", default=None)
    sp.set_defaults(func=cmd_lineage)

    sp = sub.add_parser("ask", help="natural language -> SQL -> rows")
    sp.add_argument("question")
    sp.set_defaults(func=cmd_ask)

    sp = sub.add_parser("attribution", help="dimension contribution decomposition")
    sp.add_argument("--metric", default="pay_success_rate")
    sp.add_argument("--day", default=None)
    sp.add_argument("--dims", default="country,channel")
    sp.set_defaults(func=cmd_attribution)

    sp = sub.add_parser("eval", help="text-to-sql evaluation, semantic vs baseline")
    sp.add_argument("--limit", type=int, default=None)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_eval)

    sp = sub.add_parser("ablation", help="three-arm ablation against a real LLM (A/B/C)")
    sp.add_argument("--arms", default="A,B,C,D", help="comma separated subset of A,B,C,D")
    sp.add_argument("--limit", type=int, default=None, help="first N cases only (smoke test)")
    sp.add_argument("--sample", type=int, default=None, help="deterministic stride sample of N cases")
    sp.add_argument("--anchor", default=None, help="override anchor date (YYYY-MM-DD)")
    sp.add_argument("--interval", type=float, default=0.2, help="min seconds between LLM calls")
    sp.add_argument("--vocab-source", default=None, choices=["kb", "static"],
                    help="D arm vocabulary source: kb (retrieval) or static (control)")
    sp.add_argument("--out", default="evals/results/ablation.json")
    sp.add_argument("--markdown", default="evals/results/ablation.md")
    sp.set_defaults(func=cmd_ablation)

    sp = sub.add_parser("demo", help="full end-to-end demo")
    common(sp)
    sp.add_argument("--day", default=None)
    sp.add_argument("--case-limit", type=int, default=None)
    sp.add_argument("--out", default="data/demo_report.json")
    sp.set_defaults(func=cmd_demo)

    sp = sub.add_parser("serve", help="run the FastAPI app")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8000)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("mcp", help="run the MCP stdio server")
    sp.set_defaults(func=cmd_mcp)

    sp = sub.add_parser("kb", help="knowledge base: ingest / stats / search")
    kb_sub = sp.add_subparsers(dest="kb_command", required=True)

    kbi = kb_sub.add_parser("ingest", help="chunk + embed the corpus into the store")
    kbi.add_argument("--backend", default=None, help="ollama|openai_compat|sparse (default: auto)")
    kbi.add_argument("--keep", action="store_true", help="do not reset existing documents")

    kb_sub.add_parser("stats", help="documents / chunks / backend / dim / corpus hash")

    kbs = kb_sub.add_parser("search", help="retrieve chunks for a query")
    kbs.add_argument("query")
    kbs.add_argument("-k", type=int, default=5)
    kbs.add_argument("--method", default=None, choices=["sparse", "dense", "hybrid"])
    kbs.add_argument("--backend", default=None)
    kbs.add_argument("--show-text", action="store_true")

    sp.set_defaults(func=cmd_kb)

    return p


def main(argv: Sequence[str] | None = None) -> int:
    _utf8_stdout()
    args = build_parser().parse_args(argv)
    settings = get_settings()
    try:
        return int(args.func(args, settings) or 0)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("hint: run `python -m paymetric.cli build` first", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
