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
A write transaction is at a flush exactly when it published one: after each commit, outside the
timed window, its writer reads `bitbm25.backend_flushes()` (`FLUSHES`: one counter in its backend's
memory, which only that connection's statements raise; no index is read), and the rise is the
transaction's flushes (`Insert.flushed`). The at-flush figures and `flushes` are those transactions'.
The sampler's readings place each flush in time (`flush_timeline`, at its 1-s resolution: each
interval over which the pending list's rows fell, flushes within one interval being one, and the
slowest write transaction overlapping it, the flusher's own or one held behind it). The sampler is
a ninth client: its `index_info` opens the index's view once a second, so it maps every new segment
and sweeps once a minute (and would build a cache file a publisher failed to write).

    uv run python -m bench.writes --pg-search-docker --commit <ours, short> [--ours-setting NAME=VALUE ...] \\
        [--minutes 30] [--writers 8] [--rate 200] [--readers 8] [--rows 500000] [--index-options ...] [--out PATH]

`--pg-search-docker` (lead decisions 22 and 25, for D6) runs the same benchmark on pg_search beside
ours, as `bench.wave --pg-search-docker` runs the wave's workloads: Docker and the image (ParadeDB's,
with ours built in at `--commit`, its label checked) are checked before the bench lock; Docker's
start, the image's build and its base's pull are the user's. Under the lock, with the shared server
stopped, one container (`competitors.Container`: `wave.SERVER`'s settings less its port) holds two
databases: `ours`, our table and index (`--index-options`, `--ours-setting` as the database's
settings), and `theirs`, a copy of it made before either runs (`CREATE DATABASE ... TEMPLATE ours`:
the same rows and heap) with pg_bitbm25 dropped and pg_search's index built as the README's
benchmark builds it (`engines.postgres.pg_search_index`). The same phases run on each, ours first;
ours' database is dropped before pg_search's run, so its leftover VACUUMs don't load it. Writers run
the same statements on both. Readers run `reader_sql`'s statement: pg_search's exact counterpart of
ours as `competitors.translate` makes it, or none, the queries then reading "not supported: <why>".
pg_search's sampler reads what it shows (`paradedb.index_info`: its visible segments, each one's live
and deleted documents); it has no pending list, generation or merge threshold, so the flush and
at-flush figures and the debt trigger read None (not observed). No answers are checked on either
engine: the rows change under the queries.
"""

import argparse
import array
import json
import math
import multiprocessing
import random
import re
import sys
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
# the flushes this writer's backend has published (bitbm25 D3 review M11)
FLUSHES = "SELECT bitbm25.backend_flushes()"
# pg_search's segments: a row a visible segment (num_docs live, num_deleted deleted); read by column
# name, the set of columns differing between its versions
PG_SEARCH_INFO = "SELECT * FROM paradedb.index_info(%s::regclass)"
INDEX_STATE = {
    "bitbm25": "bitbm25.index_info once a second: generation, pending rows, segments, the largest excluded share of a listed segment",
    "pg_search": ("paradedb.index_info once a second: visible segments and the largest deleted share of a segment "
                  "(num_deleted / (num_docs + num_deleted)); pg_search shows no pending list, generation or merge threshold, "
                  "so flushes, the at-flush figures and the debt trigger are not observed (None)"),
}


class Insert(NamedTuple):
    t: float  # seconds into the phase, at the transaction's start
    ms: float
    flushed: float  # the flushes it published (its backend's backend_flushes() rose by that); NaN: not read (pg_search)
    generation: int  # the index's generation at the first reading after it


class Query(NamedTuple):
    t: float
    ms: float


class Sample(NamedTuple):
    t: float
    debt: float  # the largest excluded / rows of a listed segment (pg_search: deleted / all docs)
    segments: int
    unlisted: int  # segments index_info didn't list one by one
    generation: int | None = 0  # None: the engine shows none (pg_search)
    pending: int | None = 0  # rows in the pending list; None: the engine shows none (pg_search)


def _pct(xs, p: float) -> float | None:
    """The p-th percentile, interpolated linearly between the closest ranks; None for no values."""
    import numpy as np

    return float(np.percentile(xs, p)) if len(xs) else None


def _flush_intervals(samples: list[Sample]) -> list[tuple[int, int]]:
    """The sampler intervals (i, i + 1) over which the pending list's rows fell: a flush ran (none
    where the engine shows no pending list)."""
    return [(i, i + 1) for i in range(len(samples) - 1)
            if samples[i].pending is not None and samples[i + 1].pending is not None and samples[i + 1].pending < samples[i].pending]


def label_inserts(inserts, samples: list[Sample]):
    """Write transactions as (t, ms, flushes) rows (flushes NaN where not read: pg_search's), into
    `Insert`'s columns (t, ms, flushed, generation): the generation is the one the first reading at
    or after its end saw (the last reading's when none is; NaN where the engine shows no
    generation)."""
    import numpy as np

    ins = np.asarray(inserts, dtype=float).reshape(-1, 3)
    out = np.full((len(ins), 4), np.nan)
    out[:, :3] = ins
    if not len(ins) or not samples:
        return out
    ts = np.array([s.t for s in samples])
    gens = np.array([np.nan if s.generation is None else s.generation for s in samples], dtype=float)
    end = ins[:, 0] + ins[:, 1] / 1000
    out[:, 3] = gens[np.minimum(np.searchsorted(ts, end, side="left"), len(ts) - 1)]
    return out


def summarize(inserts, queries, reference, samples: list[Sample], threshold: float | None, window_s: float = WINDOW_S) -> dict:
    """The run's numbers and spec §9's two triggers for D3 (None when the run can't tell).
    `inserts` and `queries` are sequences of `Insert` and `Query`, or arrays of their columns.
    The at-flush figures are the transactions that published a flush (`Insert.flushed`); without
    flush counts (pg_search's writers read none) they are None, not observed, as is the flush
    timeline without pending-list readings; without a merge threshold, so is the debt trigger."""
    import numpy as np

    ins = np.asarray(inserts, dtype=float).reshape(-1, 4)
    observed = bool(len(ins)) and not np.isnan(ins[:, 2]).all()
    q = np.asarray(queries, dtype=float).reshape(-1, 2)
    at_flush = ins[ins[:, 2] > 0]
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
    flushers = at_flush[:, 1]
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
        "flushes": int(np.nansum(ins[:, 2])) if observed else None,
        "inserts": int(len(ins)),
        "inserts_at_flush": int(len(at_flush)) if observed else None,
        "queries": int(len(q)),
        "reference_queries": int(len(reference)),
        "dead_percent_threshold": threshold,
        "segments_max": max((s.segments for s in samples), default=None),
        "debt_unlisted_max": max((s.unlisted for s in samples), default=None),
        "windows": windows,
        "flush_timeline": timeline,
        "flusher_p50_ms": _pct(flushers, 50),
        "flusher_max_ms": float(flushers.max()) if len(flushers) else None,
        "calls_for_d3": {
            "flush_spike": None if p99_at_flush is None else p99_at_flush > FLUSH_SPIKE * p50,
            "degraded_under_debt": None if threshold is None else any(
                w["query_p99_degradation"] is not None and w["query_p99_degradation"] > DEGRADATION and w["debt"] is not None and w["debt"] > threshold
                for w in windows),
        },
    }


def _connect(dsn: str, name: str = "writes"):
    """A connection named `name` (pg_stat_activity's application_name: reader<k>, writer<k>, ...)."""
    import psycopg

    c = psycopg.connect(dsn, autocommit=True, prepare_threshold=None, application_name=name)
    c.execute("SET statement_timeout = 0")
    return c


def bitbm25_index(table: str, index_options: str = "") -> str:
    """Our index: `WITH (tokenizer = 'whitespace'` and `index_options`, e.g. `, max_mutable_segment_size = 131072`."""
    return f"CREATE INDEX {table}_idx ON {table} USING bitbm25 (body) WITH (tokenizer = 'whitespace'{index_options})"


def setup(dsn: str, table: str, rows: int, seed: int, index_options: str = "") -> float:
    """A fresh table of `rows` synthetic documents (ids 0..rows-1) and its bitbm25 index
    (`bitbm25_index`); returns the index's build seconds."""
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
        c.execute(bitbm25_index(table, index_options))
        built = time.perf_counter() - t
        c.execute(f"VACUUM ANALYZE {table}")
    return built


def queries(n: int = 200, seed: int = 0) -> list[str]:
    """`n` two-term OR queries over the vocabulary's ranks 20-2000 (common to mid-frequency)."""
    rng = random.Random(seed)
    return [f"w{a} OR w{b}" for a, b in (rng.sample(range(20, 2000), 2) for _ in range(n))]


ORS = re.compile(r"\w+(?: OR \w+)*")  # an OR of plain words: what pg_search's `|||` over the words reads exactly


def reader_sql(engine: str, table: str, texts: list[str], sql: str = TOP10) -> tuple[str | None, str]:
    """The readers' statement on `engine` and "", or None and why it doesn't run there: ours as it
    is; on pg_search its exact counterpart as `competitors.translate` makes it (pdb.score of the
    key, `|||` over the OR's words), for query texts that are ORs of plain words, else "not
    supported: <why>", never a near-equivalent."""
    ours = sql.format(t=table)
    if engine == "bitbm25":
        return ours, ""
    from . import competitors

    p = competitors.translate(engine, "writes:top10", "measured", ours, texts)
    if not p.runs:
        return None, p.cell
    bad = next((t for t in texts if not ORS.fullmatch(t)), None)
    if bad is not None:
        return None, f"not supported: the query text {bad!r} isn't an OR of plain words, which {engine}'s `|||` over its words reads exactly"
    return p.sql, ""


def _read(c, k: int, table: str, work, go_wall: float, stop) -> array.array:
    """A reader: its statement (`work`: the statement and the queries) back to back, walking the
    list from its own place. Returns (t, ms) pairs, flat."""
    (sql, qs), out, i = work, array.array("d"), k
    while not stop.is_set():
        wall, s = time.time(), time.perf_counter()
        c.execute(sql, [qs[i % len(qs)]]).fetchall()
        out.extend((wall - go_wall, (time.perf_counter() - s) * 1000))
        i += 7
    return out


def _write(c, w: int, table: str, work, go_wall: float, stop) -> array.array:
    """A writer: a transaction of `batch` rows every `batch / rate` seconds on a steady schedule (a
    slow one doesn't lower the rate), with its own deletes and rewrites. Returns (t, ms, flushes)
    rows, flat: the flushes it published, read from its backend's counter after its commit, outside
    the timed window (NaN on an engine without one: pg_search); `label_inserts` adds the rest."""
    cfg, pool = work
    counted = cfg.get("engine", "bitbm25") == "bitbm25"
    flushes = c.execute(FLUSHES).fetchone()[0] if counted else math.nan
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
        published = math.nan
        if counted:
            now = c.execute(FLUSHES).fetchone()[0]
            published, flushes = now - flushes, now
        owned += ids
        out.extend((wall - go_wall, ms, published))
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


def _sample(c, table: str, t: float, engine: str = "bitbm25") -> tuple[Sample, float | None]:
    """A reading of the index's state, and its merge threshold (None: the engine has none)."""
    if engine == "pg_search":
        return _sample_pg_search(c, table, t), None
    info = c.execute(INFO, [f"{table}_idx"]).fetchone()[0]
    segs = info["segments"]
    listed = segs["first"]
    debt = max((e["excluded"] / e["rows"] for e in listed if e["rows"]), default=0.0)
    sample = Sample(t, debt, segs["count"], segs["count"] - len(listed), int(info["generation"]), int(info["pending"]["rows"]))
    return sample, info["merge_debt"]["dead_percent_threshold"]


def _sample_pg_search(c, table: str, t: float) -> Sample:
    """pg_search's visible segments and the largest deleted share of one (`PG_SEARCH_INFO`); no
    pending list or generation (None)."""
    cur = c.execute(PG_SEARCH_INFO, [f"{table}_idx"])
    cols = [d.name for d in cur.description]
    missing = sorted({"num_docs", "num_deleted"} - set(cols))
    if missing:
        raise RuntimeError(f"paradedb.index_info has no {', '.join(missing)} column (it has {', '.join(cols)}): the sampler can't read pg_search's segments")
    i, j = cols.index("num_docs"), cols.index("num_deleted")
    rows = cur.fetchall()
    sizes = [(int(r[i] or 0), int(r[j] or 0)) for r in rows]
    debt = max((d / (n + d) for n, d in sizes if n + d), default=0.0)
    return Sample(t, debt, len(rows), 0, None, None)


def _phase(dsn: str, table: str, seconds: float, readers: int, qs: list[str], writers: int = 0, cfg: dict | None = None, pools=None,
           samples: list | None = None, *, engine: str = "bitbm25", sql: str | None = None):
    """Runs `readers` (running `sql`, by default TOP10) and `writers` client processes for
    `seconds` from the moment all are connected, and `engine`'s sampler when `samples` is given.
    Returns the readers' rows and the writers' (labelled by `label_inserts`) as arrays of their
    columns. A client's or the sampler's error stops the phase and is raised."""
    import numpy as np

    ctx = multiprocessing.get_context("spawn")
    ready, results = ctx.Queue(), ctx.Queue()
    go, stop, go_wall = ctx.Event(), ctx.Event(), ctx.Value("d", 0.0)
    sql = sql or TOP10.format(t=table)
    roles = [("reader", k, (sql, qs)) for k in range(readers)] + [("writer", w, (cfg, pools[w])) for w in range(writers)]
    procs = [ctx.Process(target=_client, args=(role, k, dsn, table, work, ready, go, go_wall, stop, results), daemon=True) for role, k, work in roles]
    for p in procs:
        p.start()
    errors = [e for e in (ready.get(timeout=300) for _ in procs) if e]
    sampler, sampled = None, []
    if not errors:
        go_wall.value = time.time()
        if samples is not None:
            sampler = threading.Thread(target=_sampler, args=(dsn, table, go_wall.value, stop, samples, engine, sampled), daemon=True)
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
    errors += [e for _, _, _, e in got if e] + sampled
    if errors:
        raise RuntimeError("write benchmark: " + "; ".join(dict.fromkeys(errors)))

    def cols(role: str, n: int):
        parts = [np.frombuffer(out, dtype=float) for r, _, out, _ in got if r == role]
        return np.concatenate(parts or [np.empty(0)]).reshape(-1, n)

    return cols("reader", 2), label_inserts(cols("writer", 3), samples or [])


def _sampler(dsn: str, table: str, go_wall: float, stop, out: list[Sample], engine: str = "bitbm25", errors: list | None = None):
    """A reading every SAMPLE_S until `stop`, and one at the phase's end. An error stops the phase
    and goes into `errors` (raised by `_phase`), never a run with its readings silently cut short."""
    try:
        with _connect(dsn, "sampler") as c:
            k = 0
            while True:
                out.append(_sample(c, table, time.time() - go_wall, engine)[0])
                k += 1
                if stop.wait(max(0.0, go_wall + k * SAMPLE_S - time.time())):
                    break
            out.append(_sample(c, table, time.time() - go_wall, engine)[0])  # the phase's end
    except Exception as e:  # noqa: BLE001 - _phase raises it
        if errors is None:
            raise
        errors.append(f"sampler: {e!r}")
        stop.set()


def _vacuums(dsn: str, table: str) -> int:
    with _connect(dsn) as c:
        return c.execute("SELECT vacuum_count + autovacuum_count FROM pg_stat_user_tables WHERE relid = %s::regclass", [table]).fetchone()[0]


def measure(dsn: str, engine: str, reader: tuple[str | None, str], table: str, built: float, *, minutes: float, writers: int, rate: int,
            readers: int, rows: int, batch: int = 10, churn: float = 0.1, seed: int = 0, index_options: str = "") -> dict:
    """On a set-up table, the reference phase (`readers` alone) and then the write phase (readers,
    writers and `engine`'s sampler), `minutes` each, summarized with the run's settings. `reader`
    is `reader_sql`'s: with no statement, no reader runs and the query figures read why not."""
    import numpy as np

    from . import corpus

    cfg = {"minutes": minutes, "writers": writers, "rate": rate, "readers": readers, "rows": rows, "batch": batch, "churn": churn, "seed": seed, "index_options": index_options, "engine": engine}
    seconds = minutes * 60
    with _connect(dsn) as c:
        _, threshold = _sample(c, table, 0.0, engine)  # (the sampler reads this engine before anything runs)
    sql, why = reader
    n = readers if sql else 0
    qs = queries(seed=seed)
    reference = _phase(dsn, table, seconds, n, qs, engine=engine, sql=sql)[0] if n else np.empty((0, 2))

    vacuums = _vacuums(dsn, table)
    pools = [corpus.synthetic(POOL, seed=seed * 1000 + 500 + w) for w in range(writers)]
    samples: list[Sample] = []
    found, inserts = _phase(dsn, table, seconds, n, qs, writers, cfg, pools, samples, engine=engine, sql=sql)

    out = summarize(inserts, found, reference[:, 1], samples, threshold)
    out["vacuums"] = _vacuums(dsn, table) - vacuums
    out["query_qps"] = len(found) / seconds if sql else why
    out["reference_qps"] = len(reference) / seconds if sql else why
    out["insert_rows_per_s"] = len(inserts) * batch / seconds
    out["offered_rows_per_s"] = writers * rate
    out["samples"] = [s._asdict() for s in samples]
    out["build_s"] = built
    out["settings"] = cfg
    return out


def run(dsn: str, minutes: int = 30, writers: int = 8, rate: int = 200, readers: int = 8, *, rows: int = 500_000, batch: int = 10, churn: float = 0.1, seed: int = 0, table: str = "writes_docs", index_options: str = "") -> dict:
    """Builds the table and our index, runs the reference phase and then the write phase, `minutes`
    each, and returns `summarize`'s dict with the run's settings."""
    built = setup(dsn, table, rows, seed, index_options)
    reader = reader_sql("bitbm25", table, queries(seed=seed))
    out = measure(dsn, "bitbm25", reader, table, built, minutes=minutes, writers=writers, rate=rate, readers=readers, rows=rows, batch=batch,
                  churn=churn, seed=seed, index_options=index_options)
    return {**out, "reader": reader[0], "index": bitbm25_index(table, index_options), "index_state": INDEX_STATE["bitbm25"]}


# ---- --pg-search-docker: pg_search beside ours in one container (lead decisions 22 and 25, D6) ----

SETTING = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?")


def _lit(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def _index_pg_search(c, table: str) -> float:
    """`theirs`' index, on its copy of our table: ours dropped with pg_bitbm25, pg_search's built as
    the README's benchmark builds it (`engines.postgres.pg_search_index`, the `paradedb` engine's).
    Returns the build's seconds."""
    from .engines import postgres

    c.execute("DROP EXTENSION pg_bitbm25 CASCADE")
    c.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
    t = time.perf_counter()
    c.execute(postgres.pg_search_index(table, f"{table}_idx"))
    built = time.perf_counter() - t
    c.execute(f"VACUUM ANALYZE {table}")
    return built


def pg_search_docker(a, settings: dict, run) -> dict:
    """Ours, then pg_search, in one container of ParadeDB's image with ours built in (`a.commit`):
    `ours` set up as the native run sets up (its database settings `settings`), `theirs` a TEMPLATE
    copy of it with pg_search's index; `measure` on each, ours' database dropped before pg_search's
    run. The container is removed whatever happens."""
    from . import competitors
    from .engines import postgres

    table, seed = "writes_docs", 0
    kw = {"minutes": a.minutes, "writers": a.writers, "rate": a.rate, "readers": a.readers, "rows": a.rows, "batch": a.batch, "churn": a.churn,
          "seed": seed, "index_options": a.index_options}
    qs = queries(seed=seed)
    c = competitors.Container(competitors.ENGINES["pg_search"], a.commit, run)
    out = {"mode": "--pg-search-docker: ours, then pg_search, in one container", "image": c.image, "commit": a.commit,
           "server": " ".join(f"-c {x}" for x in competitors.settings()), "index_state": INDEX_STATE}
    c.up()
    try:
        c.ready()
        with _connect(c.dsn("bench")) as admin:
            admin.execute("DROP DATABASE IF EXISTS theirs WITH (FORCE)")
            admin.execute("DROP DATABASE IF EXISTS ours WITH (FORCE)")
            admin.execute("CREATE DATABASE ours TEMPLATE template0")
            for name, value in settings.items():
                admin.execute(f"ALTER DATABASE ours SET {name} = {_lit(value)}")
        built = setup(c.dsn("ours"), table, a.rows, seed, a.index_options)
        with _connect(c.dsn("bench")) as admin:  # the same rows and heap: a copy, made before either runs
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'ours' AND pid <> pg_backend_pid()")
            admin.execute("CREATE DATABASE theirs TEMPLATE ours")
        with _connect(c.dsn("theirs")) as con:
            theirs_built = _index_pg_search(con, table)
        for engine, db, built_s, ddl in (("bitbm25", "ours", built, bitbm25_index(table, a.index_options)),
                                         ("pg_search", "theirs", theirs_built, postgres.pg_search_index(table, f"{table}_idx"))):
            reader = reader_sql(engine, table, qs)
            got = measure(c.dsn(db), engine, reader, table, built_s, **kw)
            out["ours" if db == "ours" else engine] = {**got, "reader": reader[0] or reader[1], "index": ddl,
                                                       **({"database_settings": settings} if db == "ours" else {})}
            if db == "ours":  # its leftover autovacuum would run beside pg_search's phases
                with _connect(c.dsn("bench")) as admin:
                    admin.execute("DROP DATABASE ours WITH (FORCE)")
    finally:
        c.down()
    return out


def _docker(a, settings: dict, lock, quiet) -> dict:
    """As `bench.wave`'s competitor flags: Docker and the image checked before the bench lock, the
    shared server stopped while the container runs."""
    from . import competitors, wave

    competitors.check(["pg_search"], a.commit, competitors.run_cmd)
    with wave._unwinding(), wave.bench_lock(False, lock or wave.LOCK, quiet or wave.QUIET, who="bench.writes --pg-search-docker"):
        shared = wave._running(wave.RELEASE, wave.SHARED_DATA)
        if shared:
            wave._cmd("sh", wave.PG_SH, "stop")
        try:
            return pg_search_docker(a, settings, competitors.run_cmd)
        finally:
            if shared:
                wave._cmd("sh", wave.PG_SH, "start")


def main(argv: list[str] | None = None, lock=None, quiet=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", help="the server to run on (not with --pg-search-docker)")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--writers", type=int, default=8)
    ap.add_argument("--rate", type=int, default=200, help="each writer's rows a second")
    ap.add_argument("--readers", type=int, default=8)
    ap.add_argument("--rows", type=int, default=500_000)
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--churn", type=float, default=0.1)
    ap.add_argument("--index-options", default="", help="more of our index's WITH options, e.g. ', max_mutable_segment_size = 131072'")
    ap.add_argument("--pg-search-docker", action="store_true",
                    help="run on pg_search beside ours, in one container of ParadeDB's image with ours built in (Docker started by the user)")
    ap.add_argument("--commit", help="--pg-search-docker: our extension's commit (short), as the image's bitbm25.commit label carries it")
    ap.add_argument("--ours-setting", action="append", default=[], metavar="NAME=VALUE",
                    help="--pg-search-docker: a setting of ours' database (ALTER DATABASE ours SET), e.g. bitbm25.enable_pending_reuse=on")
    ap.add_argument("--out", help="also write the result's JSON here")
    a = ap.parse_args(argv)
    settings = {}
    for x in a.ours_setting:
        name, eq, value = x.partition("=")
        if not eq or not SETTING.fullmatch(name):
            raise SystemExit(f"--ours-setting {x!r}: NAME=VALUE, e.g. bitbm25.enable_pending_reuse=on")
        settings[name] = value
    if a.pg_search_docker:
        if a.dsn:
            raise SystemExit("--dsn is the native run's: --pg-search-docker runs on a container of its own")
        if not a.commit:
            raise SystemExit("--pg-search-docker: --commit names our extension's commit, which the image's bitbm25.commit label must carry")
        out = _docker(a, settings, lock, quiet)
    else:
        if not a.dsn:
            raise SystemExit("--dsn (the server to run on) is required, or --pg-search-docker")
        if a.commit or settings:
            raise SystemExit("--commit and --ours-setting are --pg-search-docker's")
        out = run(a.dsn, a.minutes, a.writers, a.rate, a.readers, rows=a.rows, batch=a.batch, churn=a.churn, index_options=a.index_options)
    text = json.dumps(out, indent=2)
    print(text)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
