"""CLI.

    bench prepare synthetic --docs 50000          generate corpus + queries with exact ground truth
    bench prepare stackexchange:cooking.stackexchange.com
    bench run synthetic-50000 --engines tantivy,duckdb,lance,paradedb,gin
"""

import argparse
import datetime as dt
import json
import pathlib
import platform
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import corpus, engines
from .oracle import Oracle
from .oracle_sql import SqlOracle
from .queries import from_texts, generate

RESULTS = pathlib.Path("results")
INDEXES = pathlib.Path("indexes")
K = 10


def prepare(args):
    t0 = time.perf_counter()
    real = fixed = None
    if args.source == "synthetic":
        name, docs = f"synthetic-{args.docs}", corpus.synthetic(args.docs, args.seed)
    elif args.source.startswith("stackexchange:"):
        site = args.source.split(":", 1)[1]
        name, docs = site, corpus.stackexchange(site)
    elif args.source == "msmarco":
        name, (docs, real) = f"msmarco-{args.docs}", corpus.msmarco(args.docs)
    elif args.source.startswith("paradedb:"):
        ds = args.source.split(":", 1)[1]
        name, (docs, fixed) = f"paradedb-{ds}", corpus.paradedb(ds)
    else:
        raise SystemExit(f"unknown source {args.source!r}")
    corpus.save(name, docs)
    if len(docs) > 1_000_000:  # the in-memory oracle needs several GB per million docs
        n_docs = len(docs)
        del docs
        o = SqlOracle(corpus.DATA / name / "corpus.parquet", corpus.DATA / name / "oracle.duckdb")
        assert o.n == n_docs
    else:
        o = Oracle(docs)
    print(f"oracle ready after {time.perf_counter() - t0:.0f}s", flush=True)
    qs = from_texts(o, fixed, K) if fixed else generate(o, args.queries, args.seed, K, real)
    with open(corpus.DATA / name / "queries.jsonl", "w") as f:
        for q in qs:
            f.write(json.dumps(q) + "\n")
    print(
        f"{name}: {o.n:,} docs, {len(o.vocab()[0]):,} terms, avg {o.avgdl:.0f} tokens/doc, "
        f"{len(qs)} queries, {time.perf_counter() - t0:.1f}s"
    )


def correctness(mode, q, got, docs=None):
    """top10: share of the expected results returned (ties honored). count: 1 if exact."""
    if mode == "count":
        return float(got == q["count"])
    want = min(K, q["count"])
    if want == 0:
        return float(not got)
    if q["acceptable"] is None:  # phrase with too many matches to store: check each returned doc
        phrase = f" {' '.join(q['terms'])} "
        return sum(0 <= i < len(docs) and phrase in f" {docs[i]} " for i in set(got)) / want
    return len(set(got) & set(q["acceptable"])) / want


_pools = {}  # clients -> executor: its threads, and the connections they hold, outlast a workload


def run_workload(engine, mode, kind, qs, warmup, clients=1, docs=None):
    call = engine.top10 if mode == "top10" else engine.count
    if clients > 1 and clients not in _pools:
        _pools[clients] = ThreadPoolExecutor(clients)
    pool = _pools.get(clients) if clients > 1 else None

    def warm(i, barrier=None):
        if barrier:
            barrier.wait()  # so each client thread warms up (its connection, its backend) on its share
        for _ in range(warmup):
            for q in qs[i::clients]:
                call(kind, q["terms"])

    try:
        if pool:
            list(pool.map(warm, range(clients), [threading.Barrier(clients)] * clients))
        else:
            warm(0)
    except NotImplementedError as e:
        return {"status": "unsupported", "note": str(e)}

    def timed(q):
        t0 = time.perf_counter_ns()
        try:
            got = call(kind, q["terms"])
        except NotImplementedError:
            raise  # unsupported, not an error (also when there is no warmup to find it)
        except Exception as e:  # timeouts, engine errors: count them, keep going
            return None, repr(e)[:200]
        return (time.perf_counter_ns() - t0) / 1e6, correctness(mode, q, got, docs)

    # Threads only add throughput for engines that release the GIL while searching.
    t0 = time.perf_counter()
    try:
        if pool:
            res = list(pool.map(timed, qs))
        else:
            res = [timed(q) for q in qs]
    except NotImplementedError as e:
        return {"status": "unsupported", "note": str(e)}
    wall = time.perf_counter() - t0
    done = [(ms, ok) for ms, ok in res if ms is not None]
    errors = [ok for ms, ok in res if ms is None]
    if not done:
        return {"status": "error", "errors": len(errors), "note": errors[-1]}
    a = np.array([ms for ms, _ in done])
    return {
        # a run that lost queries to errors measured a different workload: it fails (spec "Gate")
        "status": "failed" if errors else "ok",
        "queries": len(done),
        "errors": len(errors),
        "clients": clients,
        "qps": len(done) / wall,
        "p50_ms": float(np.percentile(a, 50)),
        "p95_ms": float(np.percentile(a, 95)),
        "p99_ms": float(np.percentile(a, 99)),
        "correct": float(np.mean([ok for _, ok in done])),
        "latencies_ms": [float(ms) for ms, _ in done],
        **({"note": errors[-1]} if errors else {}),
    }


def churn(engine, name, fraction):
    """Has the engine rewrite `fraction` of its rows before timing; an engine that can't is an error."""
    if not hasattr(engine, "churn"):
        raise SystemExit(f"{name} has no churn: --churn works with the Postgres engines")
    return engine.churn(fraction)


def run(args):
    docs = corpus.load(args.dataset)
    qs = [json.loads(line) for line in open(corpus.DATA / args.dataset / "queries.jsonl")]
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{stamp}-{args.dataset}.jsonl"
    env = {"machine": platform.platform(), "python": platform.python_version(), "docs": len(docs)}
    rows = []
    for name in args.engines.split(","):
        workdir = INDEXES / args.dataset / name
        shutil.rmtree(workdir, ignore_errors=True)
        workdir.mkdir(parents=True)
        e = engines.get(name)
        print(f"[{name}] building index on {len(docs):,} docs ...", flush=True)
        build_s = e.build(docs, workdir)
        base = {"engine": name, "version": e.version(), "dataset": args.dataset, **env}
        size = e.size_bytes()
        rows.append({**base, "workload": "build", "build_s": build_s, "size_mb": size and size / 2**20})
        if args.churn:
            print(f"[{name}] updating {args.churn:.0%} of the rows, then VACUUM ...", flush=True)
            took, size = churn(e, name, args.churn), e.size_bytes()
            base["churn"] = args.churn
            rows.append({**base, "workload": "churn", "build_s": took, "size_mb": size and size / 2**20})
            print(f"  churn took {took:.1f} s; the index is now {size / 2**20:.1f} MB", flush=True)
        for clients in map(int, str(args.clients).split(",")):
            for mode in ("top10", "count"):
                for kind in ("or", "and", "phrase"):
                    subset = [q for q in qs if q["kind"] == kind]
                    r = run_workload(e, mode, kind, subset, args.warmup, clients, docs)
                    rows.append({**base, "workload": f"{mode}:{kind}", **r})
                    print(f"  c={clients} {mode}:{kind:<6} {_fmt(r)}", flush=True)
        e.close()
    with open(out, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print(f"\n{report(rows)}\nresults: {out}")
    failed = [f"{r['engine']} {r['workload']} c={r['clients']}" for r in rows if r.get("status") in ("failed", "error")]
    if failed:
        raise SystemExit(f"failed (queries lost to errors): {', '.join(failed)}")


def _fmt(r):
    if r["status"] not in ("ok", "failed"):
        return f"{r['status']}: {r.get('note', '')}"
    err = f"  errors={r['errors']} FAILED: {r['note']}" if r["errors"] else ""
    return f"{r['qps']:9.1f} qps  p50 {r['p50_ms']:8.2f} ms  p99 {r['p99_ms']:8.2f} ms  correct {r['correct']:.3f}{err}"


def report(rows):
    lines = ["| engine | step | s | size MB | version |", "|---|---|---:|---:|---|"]
    for r in rows:
        if r["workload"] in ("build", "churn"):
            size = "n/a" if r["size_mb"] is None else f"{r['size_mb']:.1f}"
            lines.append(f"| {r['engine']} | {r['workload']} | {r['build_s']:.1f} | {size} | {r['version']} |")
    lines += ["", "| engine | clients | workload | qps | p50 ms | p99 ms | correct |", "|---|---:|---|---:|---:|---:|---:|"]
    for r in rows:
        if r["workload"] in ("build", "churn"):
            continue
        if r["status"] in ("ok", "failed"):
            mark = f" (FAILED: {r['errors']} errors)" if r["status"] == "failed" else ""
            lines.append(
                f"| {r['engine']} | {r['clients']} | {r['workload']} | {r['qps']:.1f}{mark} | {r['p50_ms']:.2f} | "
                f"{r['p99_ms']:.2f} | {r['correct']:.3f} |"
            )
        else:
            lines.append(f"| {r['engine']} | | {r['workload']} | {r['status']} | | | |")
    return "\n".join(lines)


def sql_oracle(args):
    from . import sql_oracle as so
    from .engines.postgres import DSN

    so.run(args.dsn or DSN, range(args.seeds), args.rows, args.statements, args.concurrent)
    print(f"sql-oracle: {args.seeds} seeds x {args.statements} statements on {args.rows} rows: all equal")


def main():
    ap = argparse.ArgumentParser(prog="bench")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="build a corpus and its query set with ground truth")
    p.add_argument(
        "source",
        help="synthetic | msmarco | paradedb:wikipedia | stackexchange:<site>, e.g. stackexchange:cooking.stackexchange.com",
    )
    p.add_argument("--docs", type=int, default=50_000, help="synthetic: docs to generate; msmarco: first N passages")
    p.add_argument("--queries", type=int, default=100, help="per query kind")
    p.add_argument("--seed", type=int, default=0)
    p.set_defaults(func=prepare)
    r = sub.add_parser("run", help="index the corpus in each engine and run every workload")
    r.add_argument("dataset", help="a folder under data/, e.g. synthetic-50000")
    r.add_argument("--engines", default="tantivy,duckdb,lance")
    r.add_argument("--warmup", type=int, default=1, help="untimed passes over each workload first")
    r.add_argument("--clients", default="1", help="concurrent client threads; a list such as 1,8 runs each")
    r.add_argument("--churn", type=float, default=0.0, help="update this share of the rows, then VACUUM, before timing (Postgres engines), e.g. 0.1")
    r.set_defaults(func=run)
    o = sub.add_parser("sql-oracle", help="compare pg_bitbm25's predicate trees with the SQL oracle under one snapshot")
    o.add_argument("--dsn", default=None, help="default: BENCH_PG_DSN")
    o.add_argument("--seeds", type=int, default=20)
    o.add_argument("--rows", type=int, default=5000)
    o.add_argument("--statements", type=int, default=50)
    o.add_argument("--concurrent", action="store_true", help="update and delete rows between comparisons (scores not compared)")
    o.set_defaults(func=sql_oracle)
    g = sub.add_parser("gate", help="paired A/B speed gate of two pg_bitbm25 refs")
    g.add_argument("dataset")
    g.add_argument("--baseline", required=True, help="a ref of the engine repository")
    g.add_argument("--candidate", required=True)
    g.add_argument("--engine-repo", default="/Volumes/ExternalData/repos/bitbm25")
    g.add_argument("--pairs", type=int, default=5)
    g.add_argument("--max-pairs", type=int, default=10)
    g.add_argument("--clients", type=lambda v: [int(x) for x in v.split(",")], default=[1, 8])
    g.add_argument("--min-seconds", type=float, default=10.0, help="each timed run repeats its queries at least this long")
    g.add_argument("--steady-rows", type=int, default=1_000_000)
    g.add_argument("--size-rows", type=int, default=1_000_000)
    g.add_argument("--skip-machine-check", action="store_true", help="smoke tests only: a judged gate needs a quiet machine")
    g.add_argument("--candidate-opts", default="", help="extra WITH options on the candidate's indexes, e.g. ', positions = false'")
    g.set_defaults(func=lambda a: __import__("bench.gate", fromlist=["gate"]).gate(a))
    args = ap.parse_args()
    args.func(args)
