"""Round 20, B7: a selective JSONB filter that has a GIN index of its own, beside a calipers index.

vecs filters with `meta @> '{"cat": 3}'` (1% of rows) under a GIN (jsonb_path_ops) index. Postgres estimates the
share for jsonb `@>` from the histogram of whole JSONB values that ANALYZE samples (`matchingsel`: at the default
statistics target, 101 entries less the two ends, blended with the 1% default), so the estimate moves in steps of
about 1% between ANALYZE runs, and the plan with it: at 1% the GIN bitmap and a sort, at 2% the calipers scan. This
script runs ANALYZE 5 times at each statistics target on `meta` (the default 100, then 1,000) and logs the rows
estimated, the plan chosen and the median time of 20 queries by it; then the medians with each plan forced, at
calipers.recall 1 and 0.95 (recall against the GIN plan's rows).

Needs the frameworks table (python -I lab/vec/frameworks.py setup) on the fw cluster. Usage: python -I lab/vec/ginest.py
"""
import statistics, sys, time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))  # (python -I leaves the script's directory off the path)
from common import Dataset, log
from frameworks import DSN, text

SQL = "SELECT id FROM docs WHERE meta @> '{{\"cat\": 3}}' ORDER BY embedding <=> '{q}' LIMIT 10"


def plan_of(c, q):
    lines = [r[0] for r in c.execute("EXPLAIN " + SQL.format(q=q)).fetchall()]
    est = next((int(l.split("rows=")[1].split()[0]) for l in lines if "docs_gin" in l or ("Filter" not in l and "rows=" in l and "docs" in l)), None)
    kind = "gin" if any("docs_gin" in l for l in lines) else "calipers" if any("docs_calipers" in l for l in lines) else "other"
    return kind, est


def timed(c, qs, sets=()):
    for s in sets:
        c.execute(s)
    ms, rows = [], []
    for q in qs:
        t0 = time.perf_counter()
        rows.append([r[0] for r in c.execute(SQL.format(q=q)).fetchall()])
        ms.append((time.perf_counter() - t0) * 1e3)
    c.execute("RESET ALL")
    c.execute("SET client_encoding = 'UTF8'")
    return statistics.median(ms), rows


def main():
    ds = Dataset("cohere-1m")
    qs = [text(ds.queries[i]) for i in range(20)]
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("SET client_encoding = 'UTF8'")
        idx = {r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'docs'::regclass")}
        if not {"docs_gin", "docs_calipers"} <= idx:
            sys.exit(f"docs needs docs_gin and docs_calipers (has {sorted(idx)})")
        truth = timed(c, qs[:1])  # (warm)
        gin_ms, truth = timed(c, qs, ["SET enable_indexscan = off"])
        for target in (100, 1000):
            c.execute(f"ALTER TABLE docs ALTER COLUMN meta SET STATISTICS {target}")
            for run in range(5):
                c.execute("ANALYZE docs")
                kind, est = plan_of(c, qs[0])
                ms, _ = timed(c, qs)
                print(f"target {target} run {run}: estimated {est} rows ({est / 1e4 if est else 0:.2f}%), plan {kind}, median {ms:.1f} ms", flush=True)
                log("gin_estimate", "cohere-1m/halfvec", case="vecs cat @> (1%)", statistics=target, run=run, est_rows=est, plan=kind, ms_median=f"{ms:.2f}")
        c.execute("ALTER TABLE docs ALTER COLUMN meta SET STATISTICS -1")
        c.execute("ANALYZE docs")
        forced = {"gin (bitmap, sort)": gin_ms}
        for recall in (1.0, 0.95):
            ms, rows = timed(c, qs, ["SET enable_bitmapscan = off", f"SET calipers.recall = {recall}"])
            got = statistics.mean(len(set(a) & set(b)) / max(1, len(b)) for a, b in zip(rows, truth))
            forced[f"calipers at {recall} (recall {got:.3f})"] = ms
        for k, v in forced.items():
            print(f"forced {k}: median {v:.1f} ms", flush=True)
            log("gin_forced", "cohere-1m/halfvec", case="vecs cat @> (1%)", plan=k, ms_median=f"{v:.2f}")


if __name__ == "__main__":
    main()
