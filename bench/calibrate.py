"""Cost calibration (bitbm25 execution-and-scale plan, Task D4): fits the planner's cost constants.

For each path kind (row unordered, row ordered, count, matcher, multi probe, parallel row), runs
over the gate's corpus at 8 selectivities record the scan's engine counters (A4's EXPLAIN (ANALYZE)
properties) and the measured time. In the same run, Postgres's own sequential and btree index
scans over the corpus table are timed against their EXPLAIN total costs: a least-squares fit gives
milliseconds per cost unit, and every measured time is divided by it, so the constants land on the
scale the planner compares with its own paths. A non-negative least-squares fit per path (R23)
gives each constant in units of cpu_operator_cost, to 2 significant digits;
`parallel_min_matches` is where the parallel path's measured time crosses the serial one's.

    python -m bench.calibrate --dsn postgresql://... --dataset wikipedia --out calibrate.json

The run (Task D4 Step 2) needs pieces B and C merged: the parallel scan's settings and every
counter below.
"""

import argparse
import datetime as dt
import itertools
import json
import math
import os
import platform
import re
import statistics
from collections import Counter

import numpy as np

CPU_OPERATOR_COST = 0.0025  # Postgres's default; the constants are multiples of it

# A4's pinned EXPLAIN properties (integers on each bitbm25 scan node), by the row key they fill
COUNTERS = {
    "Segments": "segments",
    "Segments Pruned": "segments_pruned",
    "Blocks Scored": "blocks",
    "Blocks Skipped By Bound": "blocks_skipped_bound",
    "Blocks Skipped By Filter": "blocks_skipped_filter",
    "Rows Scored": "rows",
    "Searches": "searches",
    "Heap Fetches": "heap_fetches",
    "Heap Pages": "heap_pages",
    "Cache Files Mapped": "cache_files_mapped",
    "Cache Files Built": "cache_files_built",
    "Pending Rows Searched": "pending_rows",
    "Probes": "probes",  # multi-source scans only
}
OPTIONAL = {"Probes"}

POSTGRES_PATHS = ("seqscan", "indexscan")

# Each path's fit: the row keys regressed on (R23: at most 5) and the constant each one's
# coefficient becomes. The heap columns absorb the heap's share of the time; their constants are
# reported, not written (Postgres's page and tuple costs price the heap).
_SEARCH = {"segments": "c_segment", "blocks": "c_block", "rows": "c_row"}
FITS = {
    "row_unordered": {**_SEARCH, "heap_pages": "heap_page", "heap_fetches": "heap_row"},
    "row_ordered": {**_SEARCH, "heap_pages": "heap_page", "heap_fetches": "heap_row"},
    "count": {**_SEARCH, "heap_pages": "heap_page"},
    "multi_probe": {**_SEARCH, "probes": "c_probe", "heap_pages": "heap_page"},
    # cost.rs: a sequential scan's cost, then tuples * width / 8 operators of analysis
    "matcher": {"width8": "c_matcher"},
}
# a part of a path's time already priced in cost units, subtracted before its fit
OFFSETS = {"matcher": "seq_cost"}

FRACTIONS = (1e-4, 3e-4, 1e-3, 3e-3, 0.01, 0.03, 0.1, 0.3)  # the 8 selectivities, of the rows
SAMPLE = 100_000


# ---- the fit ----


def nnls(X: "np.ndarray", y: "np.ndarray") -> "np.ndarray":
    """Non-negative least squares (R23): an unconstrained least-squares fit on every subset of
    X's columns, the best one whose coefficients are all non-negative; the other columns get 0."""
    X, y = np.asarray(X, dtype=float), np.asarray(y, dtype=float)
    n = X.shape[1]
    best, best_r = np.zeros(n), float(y @ y)
    for k in range(1, n + 1):
        for cols in itertools.combinations(range(n), k):
            c = list(cols)
            coef = np.linalg.lstsq(X[:, c], y, rcond=None)[0]
            if (coef < 0).any():
                continue
            r = float(np.sum((X[:, c] @ coef - y) ** 2))
            if r < best_r - 1e-12 * (1.0 + best_r):  # ties go to the smaller subset
                best, best_r = np.zeros(n), r
                best[c] = coef
    return best


def round2(x: float) -> float:
    """`x` to 2 significant digits."""
    return float(f"{x:.2g}")


def cost_unit(rows: list[dict]) -> float:
    """Milliseconds per planner cost unit: Postgres's own scans' times against their EXPLAIN total
    costs, least squares through the origin."""
    ref = [r for r in rows if r["path"] in POSTGRES_PATHS]
    if not ref:
        raise ValueError("no Postgres reference scans (seqscan, indexscan): the cost unit needs them")
    cost = np.array([r["cost"] for r in ref], dtype=float)
    ms = np.array([r["ms"] for r in ref], dtype=float)
    return float(cost @ ms / (cost @ cost))


def crossover(rows: list[dict]) -> float:
    """The match count from which the parallel row scan is faster than the serial one (the same
    query's on the same table) at every larger count: interpolated in log(matches) between the last run it was slower and the next;
    the smallest count run if it was always faster, infinity if it never ended faster."""
    serial = {(r.get("table"), r["query"]): r["ms"] for r in rows if r["path"] == "row_unordered"}
    gaps = sorted((r["matches"], r["ms"] - serial[r.get("table"), r["query"]]) for r in rows if r["path"] == "parallel_row")
    if not gaps:
        raise ValueError("no parallel_row runs")
    slower = [i for i, (_, d) in enumerate(gaps) if d >= 0]
    if not slower:
        return round2(gaps[0][0])
    i = slower[-1]
    if i == len(gaps) - 1:
        return math.inf
    (m0, d0), (m1, d1) = gaps[i], gaps[i + 1]
    t = d0 / (d0 - d1)
    return round2(math.exp(math.log(m0) + t * (math.log(m1) - math.log(m0))))


def fit(rows: list[dict], path: str) -> dict[str, float]:
    """`path`'s constants in units of cpu_operator_cost, 2 significant digits, from `rows` (that
    path's runs and Postgres's reference scans); for `parallel_row`, `parallel_min_matches`."""
    if path == "parallel_row":
        m = crossover(rows)
        return {"parallel_min_matches": m if math.isinf(m) else int(m)}
    spec = FITS[path]
    runs = [r for r in rows if r["path"] == path]
    if len(runs) < len(spec):
        raise ValueError(f"{path}: {len(runs)} runs for {len(spec)} constants")
    unit = cost_unit(rows)
    offset = OFFSETS.get(path)
    X = np.array([[r[k] for k in spec] for r in runs], dtype=float)
    y = np.array([r["ms"] / unit - (r[offset] if offset else 0.0) for r in runs])
    coef = nnls(X, y)
    return {name: round2(c / CPU_OPERATOR_COST) for name, c in zip(spec.values(), coef)}


# ---- the run ----


def _nodes(node: dict):
    yield node
    for child in node.get("Plans", []):
        yield from _nodes(child)


_LEAF_FILTER = re.compile(r"bitbm25\.leaf\('\d+'::bigint, \d+\)")


def counters(plan, need: bool = True) -> dict:
    """A plan's (EXPLAIN (ANALYZE, FORMAT JSON)) bitbm25 scans' counters, summed over the scans,
    under COUNTERS' keys, with the scan's provider, mode, width and matches (rows over every loop),
    whether a multi scan probes a source (`probed`) and the workers its Gathers launched. A multi
    scan's probes are its Probes counter (a scan with scores probes inside) plus, without scores,
    its Filter's `bitbm25.leaf` calls, one per candidate: the rows the Filter passed and removed. A
    scan whose counters are hidden (row-level security) is refused, and with `need` one without
    them (a build before A4's), and a probing scan whose Filter holds anything beside one leaf
    call (its calls would not be the candidates)."""
    if isinstance(plan, str):
        plan = json.loads(plan)
    top = plan[0]["Plan"] if isinstance(plan, list) else plan["Plan"]
    out = {k: 0 for k in COUNTERS.values()}
    out.update(provider=None, mode=None, width=0, matches=0, workers_launched=0, probed=False)
    scans = 0
    for n in _nodes(top):
        out["workers_launched"] += n.get("Workers Launched", 0)
        if not str(n.get("Custom Plan Provider", "")).startswith("bitbm25"):
            continue
        scans += 1
        missing = [p for p in COUNTERS if p not in OPTIONAL and p not in n]
        if "Engine Counters" in n or (need and missing):
            why = n.get("Engine Counters", "missing")
            raise ValueError(f"bitbm25 scan without its engine counters ({why}): {', '.join(missing)}")
        for p, k in COUNTERS.items():
            out[k] += n.get(p, 0)
        if "Probed" in n:
            out["probed"] = True
            f = n.get("Filter")
            if f is not None:
                if not _LEAF_FILTER.fullmatch(f):
                    raise ValueError(f"a probing scan's Filter is not one bitbm25.leaf call: {f}")
                out["probes"] += round((n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)) * n.get("Actual Loops", 1))
        out["provider"] = out["provider"] or n["Custom Plan Provider"]
        out["mode"] = out["mode"] or n.get("Mode")
        out["width"] = max(out["width"], n.get("Plan Width", 0))
        out["matches"] += round(n.get("Actual Rows", 0) * n.get("Actual Loops", 1))
    if not scans:
        raise ValueError("no bitbm25 scan in the plan")
    return out


def _postgres_node(plan) -> dict:
    top = plan[0]["Plan"]
    return next(n for n in _nodes(top) if n["Node Type"] in ("Seq Scan", "Index Scan"))


def _explain(c, sql: str, reps: int) -> tuple[float, list]:
    """The median Execution Time of `reps` runs after one that warms the caches (TIMING OFF: no
    per-row clock reads; the counters are still collected, the node being instrumented), and the
    last run's plan."""
    times, plan = [], None
    for _ in range(reps + 1):
        plan = c.execute("EXPLAIN (ANALYZE, TIMING OFF, SUMMARY ON, FORMAT JSON) " + sql).fetchone()[0]
        if isinstance(plan, str):
            plan = json.loads(plan)
        times.append(plan[0]["Execution Time"])
    return statistics.median(times[1:]), plan


def _reset(c, settings: list[str]):
    for s in settings:
        c.execute("RESET " + s.split()[1])


def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def terms(texts: list[str], fractions=FRACTIONS, per: int = 3) -> list[list[str]]:
    """For each fraction, the `per` words whose document frequency is nearest that fraction of the
    texts (in log ratio), no word twice and none a TINQL operator."""
    df = Counter(w for t in texts for w in set(t.split()) if w.upper() not in ("AND", "OR", "NOT"))
    n, used, out = len(texts), set(), []
    for f in fractions:
        near = sorted((abs(math.log(d / n / f)), w) for w, d in df.items() if w not in used)
        pick = [w for _, w in near[:per]]
        used.update(pick)
        out.append(pick)
    return out


def queries(words: list[list[str]]) -> list[str]:
    """Each selectivity's one-, two- and three-word OR queries (the rows scored and the matches
    differ once a row holds several words, which separates c_row from the heap's per-row cost)."""
    return [" OR ".join(ws[:k]) for ws in words for k in range(1, len(ws) + 1)]


def probe_pairs(titles: list[str], body_words: list[list[str]]) -> list[tuple[str, str]]:
    """The multi probe's (body query, title query) pairs: each title query (the driving source, at
    every selectivity) beside the broadest selectivity's first body word, a search dearer than
    probing the title's candidates while they are few (the planner streams both sources past
    that: those runs are `multi_streamed`, recorded and not fitted)."""
    return [(body_words[-1][0], t) for t in titles]


# path -> (tables, settings, SQL with {t} the table, {q} the body query and {qt} the title's).
# Tables: "one", the corpus table, its body index one segment (built at once); "eight", a copy
# whose body index has 8 segments (`target_segment_count`), which a parallel scan divides among
# its participants and which separates the per-segment cost from the rest. The parallel row path
# zeroes Postgres's parallel setup and tuple costs so that it is planned at every selectivity
# (its measured time is what the crossover compares, not its cost).
PATHS = {
    "row_unordered": (("one", "eight"), [], "SELECT id FROM {t} WHERE body ==> {q}"),
    "row_ordered": (("one", "eight"), [], "SELECT id FROM {t} WHERE body ==> {q} ORDER BY bitbm25.score(ctid) DESC LIMIT 10"),
    "count": (("one", "eight"), [], "SELECT count(*) FROM {t} WHERE body ==> {q}"),
    # a `==>` under OR beside a column no index answers: the matcher scan
    "matcher": (("one",), [], "SELECT id FROM {t} WHERE body ==> {q} OR n = -1"),
    "multi_probe": (("one",), ["SET bitbm25.debug_multi_index = 'intersect'"], "SELECT id FROM {t} WHERE title ==> {qt} AND body ==> {q}"),
    "parallel_row": (
        ("eight",),
        ["SET max_parallel_workers_per_gather = 2", "SET bitbm25.max_parallel_workers = 2", "SET bitbm25.parallel_min_matches = 0",
         "SET parallel_setup_cost = 0", "SET parallel_tuple_cost = 0"],
        "SELECT id FROM {t} WHERE body ==> {q}",
    ),
}


def label(path: str, row: dict) -> str:
    """The path a run's plan is: `path` itself, or `multi_streamed` for a multi probe's intersect
    that streams every source (recorded, read by no fit); any other plan is refused."""
    if path == "multi_probe" and row["provider"] == "bitbm25 multi" and not row["probed"]:
        return "multi_streamed"
    ok = {
        "row_unordered": row["provider"] == "bitbm25" and row["workers_launched"] == 0,
        "row_ordered": row["provider"] == "bitbm25",
        "count": row["provider"] == "bitbm25 count",
        "matcher": row["mode"] == "matcher",
        "multi_probe": row["provider"] == "bitbm25 multi" and row["probed"],
        "parallel_row": row["provider"] == "bitbm25" and row["workers_launched"] > 0,
    }[path]
    if not ok:
        raise ValueError(f"{path}: the plan is not that path: {row}")
    return path


def tables(table: str) -> dict[str, str]:
    """PATHS' table names: the corpus table and its eight-segment copy."""
    return {"one": table, "eight": f"{table}_eight"}


def setup(c, docs: list[str], table: str):
    """The corpus table (id, body, its first 8 words as title, an unindexed n), a whitespace
    bitbm25 index on body (one segment) and one on title, and a copy of it with its body index in
    8 segments; each kept when it exists."""
    c.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
    one, eight = tables(table).values()
    if not c.execute("SELECT to_regclass(%s) IS NOT NULL", [one]).fetchone()[0]:
        c.execute(f"CREATE TABLE {one} (id bigint PRIMARY KEY, body text, title text, n int NOT NULL DEFAULT 0)")
        with c.cursor().copy(f"COPY {one} (id, body, title) FROM STDIN") as cp:
            for i, d in enumerate(docs):
                cp.write_row((i, d, " ".join(d.split()[:8])))
        c.execute(f"CREATE INDEX {one}_body ON {one} USING bitbm25 (body) WITH (tokenizer = 'whitespace')")
        c.execute(f"CREATE INDEX {one}_title ON {one} USING bitbm25 (title) WITH (tokenizer = 'whitespace')")
        c.execute(f"VACUUM ANALYZE {one}")
    if not c.execute("SELECT to_regclass(%s) IS NOT NULL", [eight]).fetchone()[0]:
        c.execute(f"CREATE TABLE {eight} (id bigint PRIMARY KEY, body text, title text, n int NOT NULL DEFAULT 0)")
        c.execute(f"INSERT INTO {eight} SELECT * FROM {one} ORDER BY id")
        c.execute(f"CREATE INDEX {eight}_body ON {eight} USING bitbm25 (body) WITH (tokenizer = 'whitespace', target_segment_count = 8)")
        c.execute(f"VACUUM ANALYZE {eight}")
    c.execute("CHECKPOINT")


def collect(c, docs: list[str], table: str, paths: list[str], reps: int = 5) -> list[dict]:
    """Every run's row: Postgres's reference scans (path, cost, ms), then each path's queries at
    the 8 selectivities (path, query, ms and the counters)."""
    n = len(docs)
    rows = []
    serial = ["SET max_parallel_workers_per_gather = 0"]
    seq = serial + ["SET enable_indexscan = off", "SET enable_bitmapscan = off"]
    for s in seq:
        c.execute(s)
    ms, plan = _explain(c, f"SELECT * FROM {table}", reps)
    node = _postgres_node(plan)
    if node["Node Type"] != "Seq Scan":
        raise ValueError(f"seqscan: planned {node['Node Type']}")
    seq_cost = plan[0]["Plan"]["Total Cost"]
    rows.append({"path": "seqscan", "query": "all", "cost": seq_cost, "ms": ms})
    _reset(c, seq)
    index = serial + ["SET enable_seqscan = off", "SET enable_bitmapscan = off"]
    for s in index:
        c.execute(s)
    for f in FRACTIONS:
        k = max(1, round(f * n))
        ms, plan = _explain(c, f"SELECT * FROM {table} WHERE id < {k}", reps)
        if _postgres_node(plan)["Node Type"] != "Index Scan":
            raise ValueError(f"indexscan: planned {_postgres_node(plan)['Node Type']}")
        rows.append({"path": "indexscan", "query": f"id < {k}", "cost": plan[0]["Plan"]["Total Cost"], "ms": ms})
    _reset(c, index)

    sample = docs[:: max(1, n // SAMPLE)]  # document frequencies from at most SAMPLE rows
    body_words = terms(sample)
    body = queries(body_words)
    title = queries(terms([" ".join(d.split()[:8]) for d in sample]))
    named = tables(table)
    for path in paths:
        on, settings, sql = PATHS[path]
        settings = (["SET max_parallel_workers_per_gather = 0"] if path != "parallel_row" else []) + settings
        for s in settings:
            c.execute(s)
        pairs = probe_pairs(title, body_words) if path == "multi_probe" else [(q, None) for q in body]
        for t in (named[k] for k in on):
            for q, qt in pairs:
                ms, plan = _explain(c, sql.format(t=t, q=_q(q), qt=_q(qt) if qt else None), reps)
                row = {"path": path, "table": t, "query": q, "ms": ms, "cost": plan[0]["Plan"]["Total Cost"], **counters(plan, need=path != "matcher")}
                row["path"] = label(path, row)
                if qt:
                    row["title_query"] = qt
                if path == "matcher":
                    tuples = c.execute("SELECT reltuples FROM pg_class WHERE oid = %s::regclass", [t]).fetchone()[0]
                    row.update(seq_cost=seq_cost, tuples=tuples, width8=tuples * row["width"] / 8)
                rows.append(row)
        _reset(c, settings)
    return rows


def run(dsn: str, dataset: str, *, reps: int = 5, table: str = "calibrate_docs", paths: list[str] | None = None) -> dict:
    """Collects every path's runs on `dataset`'s table and fits each path; returns the rows, the
    cost unit and the constants, with the machine and the server's cost settings."""
    import psycopg

    from . import corpus

    paths = paths or list(PATHS)
    c = psycopg.connect(dsn, autocommit=True)
    c.execute("SET statement_timeout = 0")
    op = float(c.execute("SHOW cpu_operator_cost").fetchone()[0])
    if op != CPU_OPERATOR_COST:
        raise ValueError(f"cpu_operator_cost is {op}, not the default {CPU_OPERATOR_COST} the constants are multiples of")
    docs = corpus.load(dataset)
    setup(c, docs, table)
    rows = collect(c, docs, table, paths, reps)
    settings = {s: c.execute(f"SHOW {s}").fetchone()[0] for s in ("server_version", "seq_page_cost", "random_page_cost", "cpu_tuple_cost", "cpu_index_tuple_cost", "cpu_operator_cost", "effective_cache_size", "shared_buffers")}
    c.close()
    return {
        "date": dt.datetime.now().isoformat(timespec="seconds"),
        "machine": {"platform": platform.platform(), "machine": platform.machine(), "cpus": os.cpu_count()},
        "dataset": dataset,
        "rows_in_table": len(docs),
        "settings": settings,
        "ms_per_unit": cost_unit(rows),
        "constants": {p: fit(rows, p) for p in paths},
        "not_fitted": {"multi_streamed": sum(r["path"] == "multi_streamed" for r in rows)},
        "runs": rows,
    }


def main():
    ap = argparse.ArgumentParser(prog="python -m bench.calibrate", description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--dataset", required=True, help="a corpus under data/ (the gate's)")
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--table", default="calibrate_docs")
    ap.add_argument("--paths", nargs="*", choices=list(PATHS), help="default: every path")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    r = run(a.dsn, a.dataset, reps=a.reps, table=a.table, paths=a.paths)
    with open(a.out, "w") as f:
        json.dump(r, f, indent=1)
    print(json.dumps({"ms_per_unit": r["ms_per_unit"], "constants": r["constants"], "not_fitted": r["not_fitted"]}, indent=1))


if __name__ == "__main__":
    main()
