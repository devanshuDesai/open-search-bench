"""The write benchmark (bitbm25 execution-and-scale plan, Task D2; spec §9): writers inserting at a
steady rate while clients query, merges in VACUUM only; it decides whether bitbm25 needs background
merging (D3).

    uv run python -m bench.writes --dsn postgresql://... [--minutes 30] [--writers 8] [--rate 200] \\
        [--readers 8] [--rows 500000] [--index-options ', ...'] [--out PATH]

`run` builds its own table (`rows` synthetic documents, `corpus.synthetic`'s Zipf vocabulary) and
bitbm25 index, then runs two phases of `minutes` each on it:

- the reference: `readers` clients, each running top-10 OR queries back to back, and no writers;
- the write phase: the same readers, and `writers` clients, each committing a transaction of `batch`
  new rows every `batch / rate` seconds (`rate` is each writer's rows a second), which also deletes
  and rewrites `churn` × `batch` of the writer's own rows, so VACUUM has rows to exclude and merge
  debt can build. A write transaction is timed from its first statement to its commit, and nothing
  else runs on a writer's connection.

Every client is a process of its own, so no client's latency includes waiting for another's
interpreter lock. A sampler on a connection of its own reads `bitbm25.index_info` once a second
(`SAMPLE_S`): the index's generation, pending rows, segments and merge debt, the largest excluded
fraction (excluded / rows) of any listed segment, the unit `dead_percent_threshold` is in.
`index_info` lists 64 segments one by one; `debt_unlisted_max` says how many more there were.
A flush is seen as a sampler interval over which the pending list's rows fell (`flush_timeline`;
flushes within one interval are one), and a write transaction is at a flush when it overlaps such
an interval (`label_inserts`): at-flush figures are at the sampler's 1-s resolution, and include the
transactions that merely ran in a flush's second.
"""

import argparse
import array
import json
import multiprocessing
import random
import threading
import time
from typing import NamedTuple

WINDOW_S = 10.0  # the windows queries are judged in
SAMPLE_S = 1.0  # the sampler's period
FLUSH_SPIKE = 10.0  # spec §9: insert p99 at the flush points over 10x the median insert
DEGRADATION = 0.10  # spec §9: query p99 10% over the reference's while debt exceeds the threshold
CHUNK = 50_000  # documents generated and copied at a time
POOL = 2000  # documents each writer cycles through
TOP10 = "SELECT id FROM {t} WHERE body ==> %s ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
# (in FROM, so index_info runs once a reading; a scalar subquery's output is pulled up and runs it
# once for each expression that uses it)
INFO = "SELECT i FROM bitbm25.index_info(%s::regclass) AS i"


class Insert(NamedTuple):
    t: float  # seconds into the phase, at the transaction's start
    ms: float
    flushed: bool  # it overlaps a sampler interval over which a flush emptied the pending list
    generation: int  # the index's generation at the first reading after it


class Query(NamedTuple):
    t: float
    ms: float


class Sample(NamedTuple):
    t: float
    debt: float  # the largest excluded / rows of a listed segment
    segments: int
    unlisted: int  # segments index_info didn't list one by one
    generation: int = 0
    pending: int = 0  # rows in the pending list


def _pct(xs, p: float) -> float | None:
    """The p-th percentile, interpolated linearly between the closest ranks; None for no values."""
    import numpy as np

    return float(np.percentile(xs, p)) if len(xs) else None


def _flush_intervals(samples: list[Sample]) -> list[tuple[int, int]]:
    """The sampler intervals (i, i + 1) over which the pending list's rows fell: a flush ran."""
    return [(i, i + 1) for i in range(len(samples) - 1) if samples[i + 1].pending < samples[i].pending]


def label_inserts(inserts, samples: list[Sample]):
    """Write transactions as (t, ms) rows, labelled from the sampler's readings into `Insert`'s
    columns (t, ms, flushed, generation): at a flush when [t, t + ms] overlaps a flush interval
    (`_flush_intervals`), the generation the first reading at or after its end saw (the last
    reading's when none is)."""
    import numpy as np

    ins = np.asarray(inserts, dtype=float).reshape(-1, 2)
    out = np.zeros((len(ins), 4))
    out[:, :2] = ins
    if not len(ins) or not samples:
        return out
    ts = np.array([s.t for s in samples])
    gens = np.array([s.generation for s in samples], dtype=float)
    start, end = ins[:, 0], ins[:, 0] + ins[:, 1] / 1000
    flushed = np.zeros(len(ins), dtype=bool)
    for a, b in _flush_intervals(samples):
        flushed |= (start <= ts[b]) & (end >= ts[a])
    out[:, 2] = flushed
    out[:, 3] = gens[np.minimum(np.searchsorted(ts, end, side="left"), len(ts) - 1)]
    return out


def summarize(inserts, queries, reference, samples: list[Sample], threshold: float, window_s: float = WINDOW_S) -> dict:
    """The run's numbers and spec §9's two triggers for D3 (None when the run can't tell).
    `inserts` and `queries` are sequences of `Insert` and `Query`, or arrays of their columns."""
    import numpy as np

    ins = np.asarray(inserts, dtype=float).reshape(-1, 4)
    q = np.asarray(queries, dtype=float).reshape(-1, 2)
    at_flush = ins[ins[:, 2] != 0]
    ref99 = _pct(np.asarray(reference, dtype=float), 99)
    p99 = _pct(q[:, 1], 99)
    windows = []
    if len(q):
        k = (q[:, 0] // window_s).astype(int)
        order = np.argsort(k, kind="stable")
        ks, starts = np.unique(k[order], return_index=True)
        for w, part in zip(ks, np.split(q[order, 1], starts[1:])):
            lo, hi = float(w * window_s), float((w + 1) * window_s)
            debts = [s.debt for s in samples if lo <= s.t <= hi]  # the readings in it, its ends included
            w99 = _pct(part, 99)
            windows.append({"t": lo, "queries": int(len(part)), "query_p99_ms": w99, "query_p99_degradation": w99 / ref99 - 1 if ref99 else None, "debt": max(debts) if debts else None})
    p50 = _pct(ins[:, 1], 50)
    p99_at_flush = _pct(at_flush[:, 1], 99)
    # each flush interval, and the slowest write transaction overlapping it (the flusher's own, or
    # one held behind it)
    timeline = []
    for a, b in _flush_intervals(samples):
        lo, hi = samples[a].t, samples[b].t
        over = ins[(ins[:, 0] <= hi) & (ins[:, 0] + ins[:, 1] / 1000 >= lo), 1]
        timeline.append({"t": lo, "t_end": hi, "pending_before": samples[a].pending, "pending_after": samples[b].pending, "generation": samples[b].generation, "segments": samples[b].segments, "inserts": len(over), "slowest_insert_ms": float(over.max()) if len(over) else None})
    slowest = [f["slowest_insert_ms"] for f in timeline if f["slowest_insert_ms"] is not None]
    return {
        "insert_p50_ms": p50,
        "insert_p99_ms": _pct(ins[:, 1], 99),
        "insert_p99_at_flush_ms": p99_at_flush,
        "insert_max_ms": float(ins[:, 1].max()) if len(ins) else None,
        "query_p50_ms": _pct(q[:, 1], 50),
        "query_p99_ms": p99,
        "query_max_ms": float(q[:, 1].max()) if len(q) else None,
        "reference_query_p99_ms": ref99,
        "query_p99_degradation": p99 / ref99 - 1 if p99 is not None and ref99 else None,
        "debt_max": max((s.debt for s in samples), default=None),
        "flushes": int(len(np.unique(at_flush[:, 3]))),
        "inserts": int(len(ins)),
        "inserts_at_flush": int(len(at_flush)),
        "queries": int(len(q)),
        "reference_queries": int(len(reference)),
        "dead_percent_threshold": threshold,
        "segments_max": max((s.segments for s in samples), default=None),
        "debt_unlisted_max": max((s.unlisted for s in samples), default=None),
        "windows": windows,
        "flush_timeline": timeline,
        "flusher_p50_ms": _pct(slowest, 50),
        "flusher_max_ms": max(slowest, default=None),
        "calls_for_d3": {
            "flush_spike": None if p99_at_flush is None else p99_at_flush > FLUSH_SPIKE * p50,
            "degraded_under_debt": any(w["query_p99_degradation"] is not None and w["query_p99_degradation"] > DEGRADATION and w["debt"] is not None and w["debt"] > threshold for w in windows),
        },
    }


def _connect(dsn: str, name: str = "writes"):
    """A connection named `name` (pg_stat_activity's application_name: reader<k>, writer<k>, ...)."""
    import psycopg

    c = psycopg.connect(dsn, autocommit=True, prepare_threshold=None, application_name=name)
    c.execute("SET statement_timeout = 0")
    return c


def setup(dsn: str, table: str, rows: int, seed: int, index_options: str = "") -> float:
    """A fresh table of `rows` synthetic documents (ids 0..rows-1) and its bitbm25 index (`WITH
    (tokenizer = 'whitespace'` and `index_options`, e.g. `, max_mutable_segment_size = 131072`);
    returns the index's build seconds."""
    from . import corpus

    with _connect(dsn) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
        c.execute(f"DROP TABLE IF EXISTS {table}")
        c.execute(f"CREATE TABLE {table} (id bigint PRIMARY KEY, body text)")
        for k, at in enumerate(range(0, rows, CHUNK)):
            docs = corpus.synthetic(min(CHUNK, rows - at), seed=seed * 1000 + k)
            with c.cursor().copy(f"COPY {table} (id, body) FROM STDIN") as cp:
                for i, d in enumerate(docs):
                    cp.write_row((at + i, d))
        t = time.perf_counter()
        c.execute(f"CREATE INDEX {table}_idx ON {table} USING bitbm25 (body) WITH (tokenizer = 'whitespace'{index_options})")
        built = time.perf_counter() - t
        c.execute(f"VACUUM ANALYZE {table}")
    return built


def queries(n: int = 200, seed: int = 0) -> list[str]:
    """`n` two-term OR queries over the vocabulary's ranks 20-2000 (common to mid-frequency)."""
    rng = random.Random(seed)
    return [f"w{a} OR w{b}" for a, b in (rng.sample(range(20, 2000), 2) for _ in range(n))]


def _read(c, k: int, table: str, work, go_wall: float, stop) -> array.array:
    """A reader: top-10 queries back to back, walking the list from its own place. Returns
    (t, ms) pairs, flat."""
    out, sql, i = array.array("d"), TOP10.format(t=table), k
    while not stop.is_set():
        wall, s = time.time(), time.perf_counter()
        c.execute(sql, [work[i % len(work)]]).fetchall()
        out.extend((wall - go_wall, (time.perf_counter() - s) * 1000))
        i += 7
    return out


def _write(c, w: int, table: str, work, go_wall: float, stop) -> array.array:
    """A writer: a transaction of `batch` rows every `batch / rate` seconds on a steady schedule (a
    slow one doesn't lower the rate), with its own deletes and rewrites. Returns (t, ms) rows, flat
    (`label_inserts` adds the rest from the sampler's readings)."""
    cfg, pool = work
    writers, rows, batch, churn = cfg["writers"], cfg["rows"], cfg["batch"], cfg["churn"]
    rng = random.Random(cfg["seed"] * 100 + w)
    owned = list(range(w, rows, writers))  # the base rows this writer may delete and rewrite
    changed = round(batch * churn)
    interval, next_id, k, out = batch / cfg["rate"], rows + w, 0, array.array("d")
    start = time.perf_counter()
    while not stop.is_set():
        if (wait := start + k * interval - time.perf_counter()) > 0 and stop.wait(wait):
            break
        ids = list(range(next_id, next_id + writers * batch, writers))
        next_id += writers * batch
        wall, s = time.time(), time.perf_counter()
        with c.transaction():
            c.execute(f"INSERT INTO {table} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [ids, [pool[(k * batch + j) % len(pool)] for j in range(batch)]])
            if changed:
                gone = [owned.pop(rng.randrange(len(owned))) for _ in range(min(changed, len(owned)))]
                c.execute(f"DELETE FROM {table} WHERE id = ANY(%s)", [gone])
                for i in rng.sample(owned, min(changed, len(owned))):
                    c.execute(f"UPDATE {table} SET body = %s WHERE id = %s", [pool[rng.randrange(len(pool))], i])
        ms = (time.perf_counter() - s) * 1000
        owned += ids
        out.extend((wall - go_wall, ms))
        k += 1
    return out


def _client(role: str, k: int, dsn: str, table: str, work, ready, go, go_wall, stop, results):
    """One client process: connects, says it is ready, runs from `go` until `stop`, then sends
    its rows (or its error, which stops the phase)."""
    try:
        with _connect(dsn, f"{role}{k}") as c:
            ready.put(None)
            go.wait()
            out = (_read if role == "reader" else _write)(c, k, table, work, go_wall.value, stop)
        results.put((role, k, out, None))
    except Exception as e:  # noqa: BLE001 - the parent raises it
        stop.set()
        ready.put(f"{role} {k}: {e!r}")
        results.put((role, k, array.array("d"), f"{role} {k}: {e!r}"))


def _sample(c, table: str, t: float) -> tuple[Sample, float]:
    info = c.execute(INFO, [f"{table}_idx"]).fetchone()[0]
    segs = info["segments"]
    listed = segs["first"]
    debt = max((e["excluded"] / e["rows"] for e in listed if e["rows"]), default=0.0)
    sample = Sample(t, debt, segs["count"], segs["count"] - len(listed), int(info["generation"]), int(info["pending"]["rows"]))
    return sample, info["merge_debt"]["dead_percent_threshold"]


def _phase(dsn: str, table: str, seconds: float, readers: int, qs: list[str], writers: int = 0, cfg: dict | None = None, pools=None, samples: list | None = None):
    """Runs `readers` and `writers` client processes for `seconds` from the moment all are
    connected, and the sampler when `samples` is given. Returns the readers' rows and the writers'
    (labelled by `label_inserts`) as arrays of their columns."""
    import numpy as np

    ctx = multiprocessing.get_context("spawn")
    ready, results = ctx.Queue(), ctx.Queue()
    go, stop, go_wall = ctx.Event(), ctx.Event(), ctx.Value("d", 0.0)
    roles = [("reader", k, qs) for k in range(readers)] + [("writer", w, (cfg, pools[w])) for w in range(writers)]
    procs = [ctx.Process(target=_client, args=(role, k, dsn, table, work, ready, go, go_wall, stop, results), daemon=True) for role, k, work in roles]
    for p in procs:
        p.start()
    errors = [e for e in (ready.get(timeout=300) for _ in procs) if e]
    sampler = None
    if not errors:
        go_wall.value = time.time()
        if samples is not None:
            sampler = threading.Thread(target=_sampler, args=(dsn, table, go_wall.value, stop, samples), daemon=True)
            sampler.start()
        go.set()
        stop.wait(seconds)
    stop.set()
    go.set()
    got = [results.get(timeout=300) for _ in procs]  # (before join: a full queue blocks its writer)
    for p in procs:
        p.join()
    if sampler:
        sampler.join()
    errors += [e for _, _, _, e in got if e]
    if errors:
        raise RuntimeError("write benchmark: " + "; ".join(dict.fromkeys(errors)))

    def cols(role: str, n: int):
        parts = [np.frombuffer(out, dtype=float) for r, _, out, _ in got if r == role]
        return np.concatenate(parts or [np.empty(0)]).reshape(-1, n)

    return cols("reader", 2), label_inserts(cols("writer", 2), samples or [])


def _sampler(dsn: str, table: str, go_wall: float, stop, out: list[Sample]):
    with _connect(dsn, "sampler") as c:
        k = 0
        while True:
            out.append(_sample(c, table, time.time() - go_wall)[0])
            k += 1
            if stop.wait(max(0.0, go_wall + k * SAMPLE_S - time.time())):
                break
        out.append(_sample(c, table, time.time() - go_wall)[0])  # the phase's end


def _vacuums(dsn: str, table: str) -> int:
    with _connect(dsn) as c:
        return c.execute("SELECT vacuum_count + autovacuum_count FROM pg_stat_user_tables WHERE relid = %s::regclass", [table]).fetchone()[0]


def run(dsn: str, minutes: int = 30, writers: int = 8, rate: int = 200, readers: int = 8, *, rows: int = 500_000, batch: int = 10, churn: float = 0.1, seed: int = 0, table: str = "writes_docs", index_options: str = "") -> dict:
    """Builds the table, runs the reference phase and then the write phase, `minutes` each, and
    returns `summarize`'s dict with the run's settings."""
    from . import corpus

    cfg = {"minutes": minutes, "writers": writers, "rate": rate, "readers": readers, "rows": rows, "batch": batch, "churn": churn, "seed": seed, "index_options": index_options}
    seconds = minutes * 60
    built = setup(dsn, table, rows, seed, index_options)
    qs = queries(seed=seed)
    reference, _ = _phase(dsn, table, seconds, readers, qs)

    vacuums = _vacuums(dsn, table)
    with _connect(dsn) as c:
        _, threshold = _sample(c, table, 0.0)
    pools = [corpus.synthetic(POOL, seed=seed * 1000 + 500 + w) for w in range(writers)]
    samples: list[Sample] = []
    found, inserts = _phase(dsn, table, seconds, readers, qs, writers, cfg, pools, samples)

    out = summarize(inserts, found, reference[:, 1], samples, threshold)
    out["vacuums"] = _vacuums(dsn, table) - vacuums
    out["query_qps"] = len(found) / seconds
    out["reference_qps"] = len(reference) / seconds
    out["insert_rows_per_s"] = len(inserts) * batch / seconds
    out["offered_rows_per_s"] = writers * rate
    out["samples"] = [s._asdict() for s in samples]
    out["build_s"] = built
    out["settings"] = cfg
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--writers", type=int, default=8)
    ap.add_argument("--rate", type=int, default=200, help="each writer's rows a second")
    ap.add_argument("--readers", type=int, default=8)
    ap.add_argument("--rows", type=int, default=500_000)
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--churn", type=float, default=0.1)
    ap.add_argument("--index-options", default="", help="more of the index's WITH options, e.g. ', max_mutable_segment_size = 131072'")
    ap.add_argument("--out", help="also write the result's JSON here")
    a = ap.parse_args()
    out = run(a.dsn, a.minutes, a.writers, a.rate, a.readers, rows=a.rows, batch=a.batch, churn=a.churn, index_options=a.index_options)
    text = json.dumps(out, indent=2)
    print(text)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
