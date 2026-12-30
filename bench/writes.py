"""The write benchmark: the write-path gates' equal-work run (bitbm25 write-path plan, Task 5), and
D2's duration run (execution-and-scale plan, Task D2; spec §9), which --pg-search-docker still runs.

    uv run python -m bench.writes --dsn postgresql://... --binary w0|w0m|head@T7|... [--build release|measure] \\
        [--tuple a,r,m,t] [--work-rows 960000] [--max-seconds 900] [--writers 8] [--rate 200] [--readers 8] \\
        [--counts N] [--aggs N] [--parallel-top10 N] [--standby-dsn ...] [--server-log PATH] [--smoke] [--out PATH]

`run` is the equal-work run: each writer commits its share of `work_rows` on a fixed schedule and
stops, the readers stop with the last writer, and a run that reaches `max_seconds` first is
incomplete. Its section below says what it records; `tuples.ROWS` says what each figure is judged
against. The rest of this docstring is D2's run (`run_minutes`, `measure`).

`run_minutes` builds its own table (`rows` synthetic documents, `corpus.synthetic`'s Zipf vocabulary) and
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

    [BENCH_DOCKER=podman] [BENCH_LOCK_DIR=...] uv run python -m bench.writes --pg-search-docker --commit <ours, short> \\
        [--server-setting NAME=VALUE ...] [--rounds 3] [--minutes 10] [--writers 8] [--rate 200] [--readers 8] [--rows 500000] [--out PATH]

`--pg-search-docker` compares pg_search with ours: `SIDES`, two of each engine, `--rounds` times in
rotating order, in one container (`competitors.Container`). The container command and the image
(ParadeDB's, with ours built in at `--commit`, its label checked) are checked before the bench lock;
starting Docker, building the image and pulling its base are the user's. The server runs at the
settings ParadeDB's image picks for the machine unless `--server-setting` gives others, always with
fsync and synchronous_commit on. The table is loaded once, without a text index, and vacuumed until
its pages are all-visible (`_settle`); each side of each round starts from a copy of that database
(`CREATE DATABASE ... TEMPLATE`), builds its index, vacuums again and runs `measure`'s two phases.
Writers run the same statements on every side. Readers run `reader_sql`'s statement: pg_search's
exact counterpart of ours as `competitors.translate` makes it. pg_search's sampler reads what it
shows (`paradedb.index_info`: its visible segments, each one's live and deleted documents); it has
no pending list, generation or merge threshold, so the flush and at-flush figures and the debt
trigger read None (not observed).

After the writers stop, `_finish` commits what a side had left to write, untimed, so all sides end
with the same rows; then every query text's count by the index must equal a sequential scan's and
the other sides' (`_counts`). `compare` holds the rules of the summary, which is written last. A
failed statement or an unequal count ends the run there, with exit code 1.

With `--defaults` the sides are `OUR_SIDES` instead: ours only, with each of the two pending-list
settings off and on. After `measure`, `_bulk` times COPYs into each side's index, and into one whose
analysis costs more. The summary judges every side against the one with neither setting.

With `--fair` pg_search is tuned for this load first (`_tune`: each of `CANDIDATES` once, briefly, then
those that helped together), and the sides are ours at its present default, pg_search's best
candidate, and the partitioned index `SIDES` gives it. Every reader prepares its statement.
"""

import argparse
import array
import dataclasses
import itertools
import json
import math
import multiprocessing
import queue
import random
import re
import statistics
import sys
import threading
import time
import traceback
from dataclasses import dataclass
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
# the rows that hold a word of each numbered OR text; the table is read whole, by no index
SCAN = ("SELECT q.k, count(DISTINCT d.id) FROM {t} d CROSS JOIN LATERAL unnest(string_to_array(d.body, ' ')) AS w(word) "
        "JOIN unnest(%s::int[], %s::text[]) AS q(k, word) ON q.word = w.word GROUP BY q.k")
SIZE = {"bitbm25": "SELECT pg_relation_size(%(i)s::regclass) + bitbm25.cache_bytes(%(i)s::regclass)",  # its cache files too
        "pg_search": "SELECT pg_relation_size(%(i)s::regclass)"}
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


def _load(c, table: str, rows: int, seed: int) -> None:
    """A fresh table of `rows` synthetic documents (ids 0..rows-1), without a text index."""
    from . import corpus

    c.execute(f"DROP TABLE IF EXISTS {table}")
    c.execute(f"CREATE TABLE {table} (id bigint PRIMARY KEY, body text)")
    for k, at in enumerate(range(0, rows, CHUNK)):
        docs = corpus.synthetic(min(CHUNK, rows - at), seed=seed * 1000 + k)
        with c.cursor().copy(f"COPY {table} (id, body) FROM STDIN") as cp:
            for i, d in enumerate(docs):
                cp.write_row((at + i, d))


def _settle(c, table: str, quiet_s: float = 10, patience_s: float = 900) -> None:
    """Vacuums until at least 99% of the table's pages are all-visible, or fails. VACUUM keeps every
    row version that another session's snapshot may see, and pg_search's background merge can hold
    one: its searches would then be timed on a table that was never vacuumed."""
    others = ("SELECT count(*) FROM pg_stat_activity WHERE backend_xmin IS NOT NULL AND pid <> pg_backend_pid() "
              "AND (datname = current_database() OR datname IS NULL)")
    visible = "SELECT relallvisible::float / greatest(relpages, 1) FROM pg_class WHERE oid = %s::regclass"
    end = time.monotonic() + patience_s
    c.execute(f"VACUUM ANALYZE {table}")
    while (share := c.execute(visible, [table]).fetchone()[0]) < 0.99:
        quiet = time.monotonic()
        while time.monotonic() - quiet < quiet_s:
            if time.monotonic() > end:
                raise RuntimeError(f"{table}: only {share:.0%} of the pages are all-visible after {patience_s} s")
            if c.execute(others).fetchone()[0]:
                quiet = time.monotonic()
            time.sleep(0.25)
        c.execute(f"VACUUM ANALYZE {table}")


def setup(dsn: str, table: str, rows: int, seed: int, index_options: str = "") -> float:
    """`_load`'s table and its bitbm25 index (`bitbm25_index`); returns the index's build seconds."""
    with _connect(dsn) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
        _load(c, table, rows, seed)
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
    """A reader: its statement (`work`: the statement, the queries, and whether to prepare it) back
    to back, walking the list from its own place. Returns (t, ms) pairs, flat."""
    (sql, qs, prepared), out, i = work, array.array("d"), k
    if prepared:
        c.prepare_threshold = 0
    while not stop.is_set():
        wall, s = time.time(), time.perf_counter()
        c.execute(sql, [qs[i % len(qs)]]).fetchall()
        out.extend((wall - go_wall, (time.perf_counter() - s) * 1000))
        i += 7
    return out


def _changes(w: int, cfg: dict, pool: list[str]):
    """Writer `w`'s transactions in order, `cfg`'s `transactions` of them (without one: no end), the
    same on every side: the new ids and texts, the ids to delete, and the rewrites as (text, id)."""
    writers, rows, batch = cfg["writers"], cfg["rows"], cfg["batch"]
    rng = random.Random(cfg["seed"] * 100 + w)
    owned = list(range(w, rows, writers))  # the base rows this writer may delete and rewrite
    changed = round(batch * cfg["churn"])
    for k in itertools.islice(itertools.count(), cfg.get("transactions")):
        first = rows + w + k * writers * batch
        ids = list(range(first, first + writers * batch, writers))
        gone = [owned.pop(rng.randrange(len(owned))) for _ in range(min(changed, len(owned)))]
        new = [(pool[rng.randrange(len(pool))], i) for i in rng.sample(owned, min(changed, len(owned)))]
        yield ids, [pool[(k * batch + j) % len(pool)] for j in range(batch)], gone, new
        owned += ids


def _commit(c, table: str, ids: list[int], texts: list[str], gone: list[int], new: list[tuple[str, int]]) -> None:
    """One of `_changes`' transactions."""
    with c.transaction():
        c.execute(f"INSERT INTO {table} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [ids, texts])
        if gone:
            c.execute(f"DELETE FROM {table} WHERE id = ANY(%s)", [gone])
        for rewrite in new:
            c.execute(f"UPDATE {table} SET body = %s WHERE id = %s", rewrite)


def _write(c, w: int, table: str, work, go_wall: float, stop) -> array.array:
    """A writer: a transaction of `batch` rows every `batch / rate` seconds on a steady schedule (a
    slow one doesn't lower the rate), with its own deletes and rewrites. Returns (t, ms, flushes)
    rows, flat: the flushes it published, read from its backend's counter after its commit, outside
    the timed window (NaN on an engine without one: pg_search); `label_inserts` adds the rest."""
    cfg, pool = work
    counted = cfg.get("engine", "bitbm25") == "bitbm25"
    flushes = c.execute(FLUSHES).fetchone()[0] if counted else math.nan
    interval, out = cfg["batch"] / cfg["rate"], array.array("d")
    start = time.perf_counter()
    for k, change in enumerate(_changes(w, cfg, pool)):
        if stop.wait(max(0.0, start + k * interval - time.perf_counter())):
            break
        wall, s = time.time(), time.perf_counter()
        _commit(c, table, *change)
        ms = (time.perf_counter() - s) * 1000
        published = math.nan
        if counted:
            now = c.execute(FLUSHES).fetchone()[0]
            published, flushes = now - flushes, now
        out.extend((wall - go_wall, ms, published))
    return out


def _finish(dsn: str, table: str, cfg: dict, pools: list[list[str]], ran: list[int]) -> None:
    """Commits, untimed, what each writer had left of its transactions when the phase stopped (it
    ran `ran[w]`), so every side ends with the same rows and its counts compare with another's."""
    with _connect(dsn, "finish") as c:
        c.execute("SET synchronous_commit = off")
        for w, pool in enumerate(pools):
            for change in itertools.islice(_changes(w, cfg, pool), ran[w], None):
                _commit(c, table, *change)


def _counts(dsn: str, engine: str, table: str, texts: list[str]) -> dict:
    """Each query text's count, by `engine`'s index and by one sequential scan of the table that
    splits every body into words and uses neither engine."""
    sql, why = reader_sql(engine, table, texts, COUNT)
    if not sql:
        raise RuntimeError(f"the counts can't be checked: {why}")
    words = [(k, word) for k, text in enumerate(texts) for word in text.split(" OR ")]
    with _connect(dsn, "counts") as c:
        scan = dict(c.execute(SCAN.format(t=table), [[k for k, _ in words], [word for _, word in words]]).fetchall())
        c.execute("SET enable_seqscan = off")
        index = [c.execute(sql, [text]).fetchone()[0] for text in texts]
    return {"index": index, "scan": [scan.get(k, 0) for k in range(len(texts))]}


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
           samples: list | None = None, *, engine: str = "bitbm25", sql: str | None = None, prepared: bool = False):
    """Runs `readers` (running `sql`, by default TOP10) and `writers` client processes for
    `seconds` from the moment all are connected, and `engine`'s sampler when `samples` is given.
    Returns the readers' rows and the writers' (labelled by `label_inserts`) as arrays of their
    columns, and how many transactions each writer committed. A client's or the sampler's error stops the phase and is raised."""
    import numpy as np

    ctx = multiprocessing.get_context("spawn")
    ready, results = ctx.Queue(), ctx.Queue()
    go, stop, go_wall = ctx.Event(), ctx.Event(), ctx.Value("d", 0.0)
    sql = sql or TOP10.format(t=table)
    roles = [("reader", k, (sql, qs, prepared)) for k in range(readers)] + [("writer", w, (cfg, pools[w])) for w in range(writers)]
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

    ran = {w: len(out) // 3 for r, w, out, _ in got if r == "writer"}
    return cols("reader", 2), label_inserts(cols("writer", 3), samples or []), [ran[w] for w in range(writers)]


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
            readers: int, rows: int, batch: int = 10, churn: float = 0.1, seed: int = 0, index_options: str = "", prepared: bool = False) -> dict:
    """On a set-up table, the reference phase (`readers` alone) and then the write phase (readers,
    writers and `engine`'s sampler), `minutes` each, summarized with the run's settings. `reader`
    is `reader_sql`'s: with no statement, no reader runs and the query figures read why not. Then,
    untimed, the writers' work is finished (`_finish`), and the index's size and `_counts` are read."""
    import numpy as np

    from . import corpus

    cfg = {"minutes": minutes, "writers": writers, "rate": rate, "readers": readers, "rows": rows, "batch": batch, "churn": churn, "seed": seed, "index_options": index_options, "engine": engine,
           "prepared": prepared}
    seconds = minutes * 60
    cfg["transactions"] = math.ceil(seconds * rate / batch)  # what each writer's schedule holds
    with _connect(dsn) as c:
        _, threshold = _sample(c, table, 0.0, engine)  # (the sampler reads this engine before anything runs)
    sql, why = reader
    n = readers if sql else 0
    qs = queries(seed=seed)
    reference = _phase(dsn, table, seconds, n, qs, engine=engine, sql=sql, prepared=prepared)[0] if n else np.empty((0, 2))

    vacuums = _vacuums(dsn, table)
    pools = [corpus.synthetic(POOL, seed=seed * 1000 + 500 + w) for w in range(writers)]
    samples: list[Sample] = []
    found, inserts, ran = _phase(dsn, table, seconds, n, qs, writers, cfg, pools, samples, engine=engine, sql=sql, prepared=prepared)

    out = summarize(inserts, found, reference[:, 1], samples, threshold)
    out["vacuums"] = _vacuums(dsn, table) - vacuums
    out["query_qps"] = len(found) / seconds if sql else why
    out["reference_query_p50_ms"] = _pct(reference[:, 1], 50)
    out["reference_qps"] = len(reference) / seconds if sql else why
    out["insert_rows_per_s"] = len(inserts) * batch / seconds
    out["offered_rows_per_s"] = writers * rate
    out["samples"] = [s._asdict() for s in samples]
    out["build_s"] = built
    out["settings"] = cfg
    _finish(dsn, table, cfg, pools, ran)
    with _connect(dsn) as c:
        out["index_bytes"] = c.execute(SIZE[engine], {"i": f"{table}_idx"}).fetchone()[0]
    out["counts"] = _counts(dsn, engine, table, qs)
    return out


def run_minutes(dsn: str, minutes: int = 30, writers: int = 8, rate: int = 200, readers: int = 8, *, rows: int = 500_000, batch: int = 10, churn: float = 0.1, seed: int = 0, table: str = "writes_docs", index_options: str = "") -> dict:
    """D2's duration run: builds the table and our index, runs the reference phase and then the
    write phase, `minutes` each, and returns `summarize`'s dict with the run's settings."""
    built = setup(dsn, table, rows, seed, index_options)
    reader = reader_sql("bitbm25", table, queries(seed=seed))
    out = measure(dsn, "bitbm25", reader, table, built, minutes=minutes, writers=writers, rate=rate, readers=readers, rows=rows, batch=batch,
                  churn=churn, seed=seed, index_options=index_options)
    return {**out, "reader": reader[0], "index": bitbm25_index(table, index_options), "index_state": INDEX_STATE["bitbm25"]}


# ---- the write-path gates' equal-work run (bitbm25 write-path plan, Task 5) ----
#
# Every writer commits its share of `work_rows` on a fixed schedule and stops; readers stop with
# the last writer, so both sides of a pair do the same work, and a run that reaches `max_seconds`
# first is incomplete (a count row). Per transaction, read after its commit and outside the timed
# window: the deltas of every observer the binary has (`tuples.OBSERVERS`), `None` where it has
# none (missing is not zero, R28). A sampler reads the index's state every second opening no
# segment (R18). WAL is attributed in one scan between the phase's insert positions (walattr).

from . import tuples

MERGE_COLUMNS = ("attempts", "merges", "no_run", "deferred_planning", "skipped_busy", "output_over_cap", "interrupted", "refused", "errored",
                 "left_over_cap", "left_excluded", "left_barrier", "left_under_target", "left_singleton", "left_not_cached", "left_damaged",
                 "left_over_budget", "release_deferred", "probes", "maps", "prepares", "examined_bytes", "extended_blocks", "publish_busy", "publish_wait_ms",
                 "plan_ms", "merge_lock_wait_ms", "flushed_segments", "flushed_bytes", "structure_waits", "structure_wait_ms", "publication_waits")
OUTCOMES = ("merges", "no_run", "deferred_planning", "skipped_busy", "output_over_cap", "interrupted")
CEILING_COUNTERS = ("attempts", "merges", "refused", "publish_busy")  # the publication ceiling's raw counts (summary.merge_counters)


def merge_counters(deltas) -> dict | None:
    """A run's raw counts for the publication ceiling (C10, C23): its writers' own backend_merges deltas summed; None where no
    delta was read (W0, a binary without the counters)."""
    ds = [d for d in deltas if d]
    return {k: sum(int(d.get(k, 0)) for d in ds) for k in CEILING_COUNTERS} if ds else None


def ceiling_id(spec: str, seed: int, fsync: bool, workload: str = "writes") -> dict:
    """The run identity (tuples.RunId) of a declared ceiling run: the caller's `variant=..,repetition=..,build=..` (--run-id; build is
    the evidence set's release digest), the run's own seed and the fsync read on its server."""
    kv = dict(x.partition("=")[::2] for x in spec.split(",") if x)
    declared = {s.variant for s in tuples.CEILING_RUNS if s.workload == workload}
    if set(kv) != {"variant", "repetition", "build"} or kv["variant"] not in declared or not kv["repetition"].isdigit() or not kv["build"]:
        raise SystemExit(f"--run-id {spec!r}: variant=<{'|'.join(sorted(declared))}>,repetition=<n>,build=<the release digest>")
    return {"workload": workload, "variant": kv["variant"], "seed": seed, "fsync": fsync, "build": kv["build"], "repetition": int(kv["repetition"])}
WAIT_PATHS = ("threshold", "extend", "publication")
# the observers writes.py itself calls (the waits schedule calls measure_hold_structure_lock and
# writepath's disk and concurrent read measure_scratch_peak; measure_pending_ids is read by the
# gate's checks, not here; trace_swaps is a setting whose lines accounting() reads)
USES = {"backend_flushes", "backend_merges", "segment_count", "measure_waits", "measure_manifest_state",
        "measure_page_accounting", "measure_heap_scope", "measure_pending_counters", "measure_pending_peaks", "measure_count_passes",
        "measure_count_corrections", "measure_single_reference", "measure_mappings", "measure_anchor"}
SMOKE = {"rows": 20_000, "work_rows": 20_000, "writers": 2, "readers": 2, "max_seconds": 60}
G2_MS = tuples.G2_MS
SAMPLE_EVERY = 20  # every 20th reader statement is sampled by the reader's sampler, off its clock (R24, R25)
COUNT = "SELECT count(*) FROM {t} WHERE body ==> %s"
AGG = "SELECT sum(id) FROM {t} WHERE body ==> %s"


@dataclass
class Mix:
    top10: int = 8
    counts: int = 0
    aggs: int = 0
    parallel_top10: int = 0

    def classes(self) -> list[str]:
        return ["top10"] * self.top10 + ["count"] * self.counts + ["aggregate"] * self.aggs + ["parallel_top10"] * self.parallel_top10


class Txn(NamedTuple):
    writer: int
    scheduled: float  # s from the phase's start: transaction k at k * batch / rate
    start: float
    commit: float
    rows: int
    flushes: int | None  # backend_flushes() delta; None: not observed
    merges: dict | None  # backend_merges() deltas, by column; None on a binary without it (W0)
    waits: int | None  # measure_waits() delta (measure builds); None on release builds
    wait_us: int | None


class Tick(NamedTuple):
    t: float
    size: int  # pg_relation_size of the index
    segments: int | None = None  # segment_count() where the binary has it
    generation: int | None = None  # measure_manifest_state where the binary has it
    manifest_segments: int | None = None
    cache_bytes: int | None = None  # the cache directory's bytes (a cross-check)
    scratch_bytes: int | None = None  # bitbm25's pgsql_tmp entries' bytes (a cross-check)
    vacuums: int | None = None  # vacuum_count + autovacuum_count
    replay_lag: float | None = None  # with a standby: replay_lag s, replay LSN, streaming
    replay_lsn: str | None = None
    streaming: bool | None = None


class TraceGap(Exception):
    """R18: the swap trace is incomplete or the census disagrees with it; the run is invalid."""


class Census(NamedTuple):
    """One table at one anchor (R18)."""
    vacuums: int | None  # vacuum_count + autovacuum_count from pg_stat_all_tables after pg_stat_clear_snapshot()
    track_counts: str  # as read back: "on", or pgstat_report_vacuum counts nothing
    vacuum_in_progress: bool  # pg_stat_progress_vacuum still had a row for the table: not quiescent


class Tracked(NamedTuple):
    """A table the accounting reconciles: its bitbm25 indexes, every one tracked, and its census at the two anchors."""
    indexes: tuple[int, ...]
    start: Census | None
    end: Census | None


class ManifestSample(NamedTuple):
    """A measure_manifest_state reading the sampler took between the anchors."""
    index: int
    generation: int
    segments: int | None


class Replay(NamedTuple):
    """One index between its anchors: the global identity end = start + added - removed over every swap traced."""
    index: int
    incarnation: int  # as a u64, the swap lines' form
    generations: tuple[int, int]  # the anchors'
    start: int
    end: int
    swaps: int
    added: int
    removed: int


class Operation(NamedTuple):
    """One index operation, keyed (index, op): a VACUUM's or a validation pass's callbacks on one index in one transaction."""
    index: int
    table: int
    op: int
    kind: str  # vacuum | validate
    ended: str  # end | abort
    cleanup_ended: bool  # an abort's phase: before or after cleanup-end
    bulk_deletes: int
    start_segments: int
    end_segments: int  # at its terminal line
    added: int  # its own swaps' (its contribution, beside the global identity: other writers swap while it runs)
    removed: int
    returned: dict | None  # what its last callback returned: its last -end line's fields


class Accounting(NamedTuple):
    replays: list[Replay]
    operations: list[Operation]  # the index operations that ended `end`
    aborted: list[Operation]  # reported apart, each with its phase
    tables: dict[int, dict]  # committed table operations, Δcensus, the aborted ones' phases, ambiguity
    ambiguous: list[str]  # why the interval is ambiguous (invalid, rerun); empty: it isn't

    def record(self) -> dict:
        return {"replays": [r._asdict() for r in self.replays], "operations": [o._asdict() for o in self.operations],
                "aborted": [o._asdict() for o in self.aborted], "tables": self.tables, "ambiguous": self.ambiguous}


class AutovacuumRun(NamedTuple):
    kind: str  # completed | cancelled
    seconds: float | None
    index_scans: int | None


class WaitEvent(NamedTuple):
    path: str  # threshold | extend | publication
    start: float  # client-side statement start (epoch s)
    completion: float
    release: float  # the helper's release time (epoch s)
    confirmed: bool  # the driver saw it waiting before the release
    acquired_us: int | None  # measure_waits' acquisition time, where read


def shares(work_rows: int, writers: int, batch: int) -> list[int]:
    """Each writer's rows: equal, whole transactions."""
    if work_rows % (writers * batch):
        raise ValueError(f"work_rows {work_rows} must be a multiple of writers x batch = {writers * batch}")
    return [work_rows // writers] * writers


def _cols(cur) -> dict:
    row = cur.fetchone()
    return dict(zip([d.name for d in cur.description], row)) if row is not None else {}


def observe_txn(conn, have: set[str]) -> dict:
    """A writer's cumulative counters, read outside its transactions: every one the binary has."""
    out = {}
    if "backend_flushes" in have:
        out["flushes"] = int(conn.execute("SELECT bitbm25.backend_flushes()").fetchone()[0])
    if "backend_merges" in have:
        out["merges"] = {k: v for k, v in _cols(conn.execute("SELECT * FROM bitbm25.backend_merges()")).items() if k in MERGE_COLUMNS}
    if "measure_waits" in have:
        w = _cols(conn.execute("SELECT * FROM bitbm25.measure_waits()"))
        out["waits"], out["wait_us"] = int(w["waits"]), int(w["wait_us"])
    return out


def _delta(before: dict, after: dict, key: str):
    if key not in after:
        return None
    if key == "merges":
        return {k: after[key][k] - before[key].get(k, 0) for k in after[key]}
    return after[key] - before[key]


def _equal_writer(c, w: int, table: str, work, go_wall: float, stop) -> list[Txn]:
    """A writer of the equal-work run: transaction k of `batch` rows at k * batch / rate s after the
    phase's start (a slow one doesn't move the schedule), its own deletes and rewrites, until its
    `share` of rows is committed or `stop` (the hard stop). Its observers are read after each
    commit, outside the timed window."""
    cfg, pool = work[0], work[1]
    pause, resume, paused = work[2] if len(work) > 2 else (None, None, None)
    have = cfg["have"]
    writers, rows, batch, churn = cfg["writers"], cfg["rows"], cfg["batch"], cfg["churn"]
    rng = random.Random(cfg["seed"] * 100 + w)
    owned = list(range(w, rows, writers))
    changed = round(batch * churn)
    interval, next_id, k, out = batch / cfg["rate"], rows + w, 0, []
    anchor = time.perf_counter() - (time.time() - go_wall)  # perf_counter at the phase's start
    before = observe_txn(c, have)
    while k * batch < cfg["share"] and not stop.is_set():
        if (wait := anchor + k * interval - time.perf_counter()) > 0 and stop.wait(wait):
            break
        if pause is not None and pause.is_set():  # the driver's quiesced point (R25): idle until resumed
            held = time.perf_counter()
            with paused.get_lock():
                paused.value += 1
            while not resume.wait(0.05) and not stop.is_set():
                pass
            with paused.get_lock():
                paused.value -= 1
            anchor += time.perf_counter() - held  # the schedule resumes where it paused: no lateness from the pause
        ids = list(range(next_id, next_id + writers * batch, writers))
        next_id += writers * batch
        s = time.perf_counter()
        with c.transaction():
            c.execute(f"INSERT INTO {table} (id, body) SELECT * FROM unnest(%s::bigint[], %s::text[])", [ids, [pool[(k * batch + j) % len(pool)] for j in range(batch)]])
            if changed:
                gone = [owned.pop(rng.randrange(len(owned))) for _ in range(min(changed, len(owned)))]
                c.execute(f"DELETE FROM {table} WHERE id = ANY(%s)", [gone])
                for i in rng.sample(owned, min(changed, len(owned))):
                    c.execute(f"UPDATE {table} SET body = %s WHERE id = %s", [pool[rng.randrange(len(pool))], i])
        e = time.perf_counter()
        after = observe_txn(c, have)
        out.append(Txn(w, k * interval, s - anchor, e - anchor, batch, _delta(before, after, "flushes"), _delta(before, after, "merges"),
                       _delta(before, after, "waits"), _delta(before, after, "wait_us")))
        before = after
        owned += ids
        k += 1
    return out


def wait_writers(finished, writers: int, stop, max_seconds: float, poll_s: float = 0.2) -> bool:
    """Waits until every writer has finished its share (`finished()` counts them) or `max_seconds`
    pass, then stops the readers. True: the work completed."""
    deadline = time.monotonic() + max_seconds
    done = False
    while True:
        if finished() >= writers:
            done = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_s)
    stop.set()
    return done


def _p(xs, p):
    return _pct(xs, p) if len(xs) else None


def verdicts(txns: list[Txn], *, plan: dict, end_s: float, query_qps: float | None, reference_qps: float | None, ticks: list[Tick]) -> dict:
    """The run's write rows: equal work, latency at the schedule and at flushes and merges, the
    outcomes, waiting inserts, G1 and G2 (R28's goal-run rows). A figure the binary can't observe
    is None."""
    import numpy as np

    service = np.array([(x.commit - x.start) * 1000 for x in txns])
    late = np.array([(x.commit - x.scheduled) * 1000 for x in txns])
    rows = int(sum(x.rows for x in txns))
    incomplete = rows < plan["work_rows"]
    interval = plan["batch"] / plan["rate"]
    per_writer = plan["work_rows"] // plan["writers"] // plan["batch"]
    backlog = 0
    if incomplete:
        for w in range(plan["writers"]):
            due = min(per_writer, math.floor(end_s / interval + 1e-6) + 1)
            backlog += max(0, due - sum(1 for x in txns if x.writer == w)) * plan["batch"]
    flushed = [x for x in txns if x.flushes]
    observed_merges = bool(txns) and all(x.merges is not None for x in txns)
    observed_waits = bool(txns) and all(x.waits is not None for x in txns)
    ms = lambda xs: np.array([(x.commit - x.start) * 1000 for x in xs])
    merged = [x for x in txns if observed_merges and x.merges.get("merges", 0) > 0]
    outcomes = None
    if observed_merges:
        outcomes = {}
        for o in OUTCOMES:
            these = ms([x for x in txns if x.merges.get(o, 0) > 0])
            outcomes[o] = {"statements": len(these), "p99_ms": _p(these, 99), "max_ms": float(these.max()) if len(these) else None}
    p99 = _p(service, 99)
    tail = [x for x, s in zip(txns, service) if p99 is not None and s >= p99 - 1e-9]
    share = sum(1 for x in tail if x.flushes or (x.merges or {}).get("merges", 0) > 0) / len(tail) if tail else None
    waiting = [x for x in txns if observed_waits and x.waits > 0]
    return {
        "rows": rows,
        "incomplete": incomplete,
        "backlog_rows": backlog,
        "achieved_rows_s": rows / end_s if end_s else None,
        "lateness_p99_ms": _p(late, 99),
        "txn10_p50_ms": _p(ms([x for x in txns if x.rows == 10]), 50),
        "g2_p99_ms": p99,
        "g2_met": None if p99 is None else p99 <= G2_MS,
        "at_flush": len(flushed),
        "at_flush_p99_ms": _p(ms(flushed), 99),
        "at_flush_max_ms": float(ms(flushed).max()) if flushed else None,
        "at_merge": len(merged) if observed_merges else None,
        "at_merge_p99_ms": _p(ms(merged), 99) if observed_merges else None,
        "at_merge_max_ms": float(ms(merged).max()) if merged else None,
        "outcomes": outcomes,
        "attempts": int(sum(x.merges.get("attempts", 0) for x in txns)) if observed_merges else None,
        "waiting_inserts": len(waiting) if observed_waits else None,
        "waiting_wait_ms": sum(x.wait_us for x in waiting) / 1000 if observed_waits else None,
        "g1_ratio": reference_qps / query_qps if query_qps and reference_qps is not None else None,
        "peak_size_abs": max((x.size for x in ticks), default=None),
        "flush_merge_share_p99": share,
    }


# ---- R18: the swap trace between two anchors, reconciled with the census ----
# The engine's lines at piece-wp (measure builds, bitbm25.trace_swaps on): `bitbm25 swap:` (measure.rs:636; Task 3's form
# without `refused=` reads as 0), `bitbm25 maintenance:` (maintenance.rs:127; its -end phases add what the callback returned)
# and `bitbm25 anchor:` (measure.rs:1049, which prints the incarnation as an i64 where the swap lines print a u64). Every
# number is one decimal, as Rust prints it; a trace line in any other form is no line of this engine's, and the trace is
# incomplete.

ANCHORS = ("start", "end")
U64 = 2**64
_N = r"(0|[1-9][0-9]*)"
_LSN = r"[0-9A-F]+/[0-9A-F]+"
_F = r"([0-9]+(?:\.[0-9]+)?)"
SWAP_KINDS = ("flush", "add", "merge", "exclusions", "recycle", "reclaim", "schema")
PHASES = ("start", "bulkdelete-start", "bulkdelete-end", "cleanup-start", "cleanup-end", "end", "incomplete", "abort")
TERMINAL = ("end", "incomplete", "abort")
TRACE = re.compile(r"bitbm25 (swap|maintenance|anchor): ")
# PostgreSQL's wraparound failsafe skips index cleanup (vacuumlazy.c:3006, PG18), so its VACUUM counts in the census with no
# index operation: R18's census reconciles only with the failsafe asserted not to have run
FAILSAFE = re.compile(r'WARNING:  bypassing nonessential maintenance of table ".*" as a failsafe after \d+ index scans')
LINES = {
    "swap": re.compile(rf"bitbm25 swap: index={_N} incarnation={_N} generation={_N} lsn={_LSN} kind=({'|'.join(SWAP_KINDS)}) "
                       rf"who=(inserter|vacuum|other) op={_N} before={_N} added={_N} removed={_N} manifest_claim_lsn={_LSN}(?: refused=([01]))?"),
    "maintenance": re.compile(rf"bitbm25 maintenance: index={_N} table={_N} op={_N} kind=(vacuum|validate) phase=({'|'.join(PHASES)}) "
                              rf"generation={_N} segments={_N}(?: num_pages={_N} num_index_tuples={_F} estimated_count=(true|false) "
                              rf"tuples_removed={_F} pages_free={_N})?"),
    "anchor": re.compile(rf"bitbm25 anchor: label=(\S+) index={_N} incarnation=(-?(?:0|[1-9][0-9]*)) generation={_N} segments={_N}"),
}


class _Swap(NamedTuple):
    pos: int
    index: int
    incarnation: int
    generation: int
    kind: str
    who: str
    op: int
    before: int
    added: int
    removed: int
    refused: bool


class _Maint(NamedTuple):
    pos: int
    index: int
    table: int
    op: int
    kind: str
    phase: str
    generation: int
    segments: int
    returned: dict | None


class _Anchor(NamedTuple):
    pos: int
    label: str
    index: int
    incarnation: int  # as a u64
    generation: int
    segments: int


def _listed(xs) -> str:
    xs = list(xs)
    return ", ".join(map(str, xs[:8])) + (f" and {len(xs) - 8} more" if len(xs) > 8 else "")


def _parse(lines: list[str], gaps: list[str]) -> tuple[list[_Swap], list[_Maint], list[_Anchor]]:
    swaps, maints, anchors = [], [], []
    for pos, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if not (m := TRACE.search(line)):
            continue
        what = m.group(1)
        f = LINES[what].fullmatch(line, m.start())
        g = f.groups() if f else ()
        past_u64 = any(x.lstrip("-").isdigit() and int(x) >= U64 for x in g if x)
        returned_off_end = what == "maintenance" and f is not None and (g[7] is not None) != g[4].endswith("-end")
        if f is None or past_u64 or returned_off_end:
            gaps.append(f"line {pos + 1}: not the engine's {what} line: {line[m.start():][:200]}")
            continue
        if what == "swap":
            swaps.append(_Swap(pos, int(g[0]), int(g[1]), int(g[2]), g[3], g[4], int(g[5]), int(g[6]), int(g[7]), int(g[8]), g[9] == "1"))
        elif what == "maintenance":
            returned = None if g[7] is None else {"num_pages": int(g[7]), "num_index_tuples": float(g[8]), "estimated_count": g[9] == "true",
                                                 "tuples_removed": float(g[10]), "pages_free": int(g[11])}
            maints.append(_Maint(pos, int(g[0]), int(g[1]), int(g[2]), g[3], g[4], int(g[5]), int(g[6]), returned))
        else:
            anchors.append(_Anchor(pos, g[0], int(g[1]), int(g[2]) % U64, int(g[3]), int(g[4])))
    return swaps, maints, anchors


def _window(index: int, anchors: list[_Anchor], gaps: list[str]) -> tuple[_Anchor, _Anchor] | None:
    """The index's two anchor lines: the trace counts only what lies between them."""
    found = {label: [a for a in anchors if a.index == index and a.label == label] for label in ANCHORS}
    for label, got in found.items():
        if len(got) != 1:
            gaps.append(f"index {index}: {len(got)} {label} anchor lines, not one")
    if any(len(got) != 1 for got in found.values()):
        return None
    (s,), (e,) = found["start"], found["end"]
    if e.pos < s.pos:
        gaps.append(f"index {index}: the end anchor precedes the start anchor")
        return None
    if s.incarnation != e.incarnation:
        gaps.append(f"index {index}: the incarnation moved between the anchors")
    return s, e


def _replay(index: int, s: _Anchor, e: _Anchor, sw: list[_Swap], gaps: list[str]) -> tuple[Replay, dict[int, int]]:
    """Every generation in (start, end] swapped exactly once, each swap's `before` the count the swaps before it leave, and the
    end anchor's count theirs: the global identity. Returns the replay and the count after each generation."""
    for x in sw:
        if x.incarnation != s.incarnation:
            gaps.append(f"index {index} generation {x.generation}: a swap of another incarnation ({x.incarnation})")
    seen: dict[int, int] = {}
    for x in sw:
        seen[x.generation] = seen.get(x.generation, 0) + 1
    if missing := [g for g in range(s.generation + 1, e.generation + 1) if g not in seen]:
        gaps.append(f"index {index}: generation{'s' if len(missing) > 1 else ''} {_listed(missing)} never swapped")
    if twice := sorted(g for g, n in seen.items() if n > 1):
        gaps.append(f"index {index}: generation{'s' if len(twice) > 1 else ''} {_listed(twice)} swapped twice")
    if outside := sorted(g for g in seen if not s.generation < g <= e.generation):
        gaps.append(f"index {index}: generation{'s' if len(outside) > 1 else ''} {_listed(outside)} traced outside the anchors ({s.generation}, {e.generation}]")
    count, at = s.segments, {s.generation: s.segments}
    for x in sorted(sw, key=lambda x: (x.generation, x.pos)):
        if x.before != count:
            gaps.append(f"index {index} generation {x.generation}: before={x.before} but the replay has {count}")
        if x.refused:  # a refused swap publishes its claims unused and changes no count
            if x.added or x.removed:
                gaps.append(f"index {index} generation {x.generation}: a refused swap with added={x.added} removed={x.removed}")
        else:
            count += x.added - x.removed
        at[x.generation] = count
    if count != e.segments:
        gaps.append(f"index {index}: the end anchor has {e.segments} segments, the trace replays {count}")
    counted = [x for x in sw if not x.refused]
    return Replay(index, s.incarnation, (s.generation, e.generation), s.segments, e.segments, len(sw), sum(x.added for x in counted),
                  sum(x.removed for x in counted)), at


def _operations(maints: list[_Maint], owner: dict[int, int], gaps: list[str]) -> dict[tuple[int, int], dict]:
    """The index operations, keyed (index, op), each one start then one terminal line, of one kind, on its index's table."""
    by: dict[tuple[int, int], list[_Maint]] = {}
    for m in maints:
        by.setdefault((m.index, m.op), []).append(m)
    ops = {}
    for (i, o), ms in by.items():
        where = f"index {i} op {o}"
        starts = [m for m in ms if m.phase == "start"]
        terms = [m for m in ms if m.phase in TERMINAL]
        if not starts:
            gaps.append(f"{where}: no start line")
        elif len(starts) > 1:
            gaps.append(f"{where}: {len(starts)} start lines (duplicate-op)")
        if not terms:
            gaps.append(f"{where}: no end, incomplete or abort line")
        elif len(terms) > 1:
            gaps.append(f"{where}: {len(terms)} terminal lines ({', '.join(m.phase for m in terms)})")
        elif len(starts) == 1 and (ms[0] is not starts[0] or ms[-1] is not terms[0]):
            gaps.append(f"{where}: its lines don't run from its start to its {terms[0].phase} line")
        if any(m.phase == "incomplete" for m in terms):
            gaps.append(f"{where}: incomplete (open at commit)")
        if len({m.kind for m in ms}) > 1:
            gaps.append(f"{where}: of kinds {', '.join(sorted({m.kind for m in ms}))}")
        for t in sorted({m.table for m in ms} - {owner[i]}):
            gaps.append(f"{where}: names table {t}, but index {i} is table {owner[i]}'s")
        cleanup = any(m.phase == "cleanup-end" for m in ms)
        end = terms[-1] if terms else None
        if end is not None and end.phase == "end" and ms[0].kind == "vacuum" and not cleanup:
            gaps.append(f"{where}: a VACUUM's end without its cleanup-end")
        returned = [m.returned for m in ms if m.returned is not None]
        ops[(i, o)] = {"index": i, "table": owner[i], "op": o, "kind": ms[0].kind, "start": starts[0] if starts else ms[0], "end": end,
                       "cleanup_ended": cleanup, "bulk_deletes": sum(m.phase == "bulkdelete-end" for m in ms),
                       "returned": returned[-1] if returned else None, "added": 0, "removed": 0, "tables": {m.table for m in ms}}
    tables_of: dict[int, set[int]] = {}
    for (_, o), x in ops.items():
        tables_of.setdefault(o, set()).update(x["tables"] | {x["table"]})
    for o, ts in sorted(tables_of.items()):
        if len(ts) > 1:
            gaps.append(f"op {o} names tables {_listed(sorted(ts))}")
    return ops


def _contributions(sw: list[_Swap], ops: dict[tuple[int, int], dict], gaps: list[str]) -> None:
    """Every VACUUM swap names an operation open where it lies, and each operation's swaps are its own contribution."""
    for x in sorted(sw, key=lambda x: x.pos):
        where = f"index {x.index} generation {x.generation}"
        if x.op == 0:
            if x.who == "vacuum":
                gaps.append(f"{where}: a VACUUM swap without its operation (op=0)")
            continue
        o = ops.get((x.index, x.op))
        if o is None or not o["start"].pos < x.pos < (o["end"].pos if o["end"] is not None else math.inf):
            gaps.append(f"{where}: op {x.op}, which no operation of index {x.index} has open")
        elif not x.refused:
            o["added"] += x.added
            o["removed"] += x.removed


def _samples(samples: list[ManifestSample], owner: dict[int, int], windows: dict, at: dict[int, dict[int, int]], gaps: list[str]) -> None:
    """Every sample lies between its index's anchors and equals the replay at its generation; none is skipped."""
    for x in samples:
        if x.index not in owner:
            gaps.append(f"a sample of index {x.index}, which no table tracks")
        elif x.index in windows:  # else its missing anchors are a gap already
            s, e = windows[x.index]
            if not s.generation <= x.generation <= e.generation:
                gaps.append(f"index {x.index}: a sample at generation {x.generation} lies outside the anchors ({s.generation} to {e.generation})")
            elif x.generation not in at[x.index]:
                gaps.append(f"index {x.index}: a sample at generation {x.generation}, which no line replays")
            elif at[x.index][x.generation] != x.segments:
                gaps.append(f"index {x.index}: the sample at generation {x.generation} read {x.segments} segments, the trace replays {at[x.index][x.generation]}")


def _census(tables: dict[int, Tracked], ops: dict[tuple[int, int], dict], gaps: list[str]) -> tuple[dict[int, dict], list[str]]:
    """Per table, its VACUUM table operations (its index operations grouped by op): every tracked index in each committed one,
    and Δcensus equal to the committed ones exactly. An abort before every tracked index's cleanup ended never reached
    pgstat_report_vacuum and isn't counted; one after may have: the interval is ambiguous."""
    out, ambiguous = {}, []
    for t, tr in sorted(tables.items()):
        for label, c in zip(ANCHORS, (tr.start, tr.end)):
            if c is None or c.vacuums is None:
                gaps.append(f"table {t}: no census at the {label} anchor")
                continue
            if c.track_counts != "on":
                gaps.append(f"table {t}: track_counts is {c.track_counts} at the {label} anchor")
            if c.vacuum_in_progress:
                gaps.append(f"table {t}: a VACUUM of it was in progress at the {label} anchor")
        by_op: dict[int, list[dict]] = {}
        for x in ops.values():
            if x["table"] == t and x["kind"] == "vacuum":
                by_op.setdefault(x["op"], []).append(x)
        tracked = tuple(sorted(tr.indexes))
        committed, aborted, late = 0, [], False
        for o, xs in sorted(by_op.items(), key=lambda kv: min(x["start"].pos for x in kv[1])):
            ends = {x["end"].phase if x["end"] is not None else None for x in xs}
            have = tuple(sorted(x["index"] for x in xs))
            if ends == {"end"}:
                committed += 1
                if have != tracked:
                    gaps.append(f"table {t} op {o}: index operations on ({_listed(have)}), the table tracks ({_listed(tracked)})")
            elif ends == {"abort"}:
                after = have == tracked and all(x["cleanup_ended"] for x in xs)
                aborted.append(f"{o} {'after' if after else 'before'} cleanup-end")
                if after:
                    late = True
                    ambiguous.append(f"table {t} op {o}: aborted after cleanup-end, so the census can't tell whether it counted")
            elif ends <= {"end", "abort"}:
                gaps.append(f"table {t} op {o}: its index operations ended differently")
        known = tr.start is not None and tr.end is not None and tr.start.vacuums is not None and tr.end.vacuums is not None
        delta = tr.end.vacuums - tr.start.vacuums if known else None
        if known and not late and delta != committed:
            gaps.append(f"table {t}: the census moved by {delta}, the committed table operations are {committed}")
        out[t] = {"committed": committed, "census": delta, "aborted": aborted, "ambiguous": late}
    return out, ambiguous


def _operation(x: dict) -> Operation:
    return Operation(x["index"], x["table"], x["op"], x["kind"], x["end"].phase, x["cleanup_ended"], x["bulk_deletes"], x["start"].segments,
                     x["end"].segments, x["added"], x["removed"], x["returned"])


def accounting(trace_lines: list[str], samples: list[ManifestSample], tables: dict[int, Tracked]) -> Accounting:
    """R18's exact accounting of the server log's lines over one run: between each tracked index's start and end anchor, every
    generation swapped once and replayed (the global identity), every sample matched, every index operation whole with every
    VACUUM swap inside its own, and each table's census exact against its committed table operations. Raises TraceGap naming
    every gap. An interval with an abort after cleanup-end is returned with `ambiguous` set: invalid, and rerun, not failed."""
    gaps: list[str] = []
    swaps, maints, anchors = _parse(trace_lines, gaps)
    owner: dict[int, int] = {}
    for t, tr in sorted(tables.items()):
        if not tr.indexes:
            gaps.append(f"table {t}: tracks no bitbm25 index")
        for i in tr.indexes:
            if owner.setdefault(i, t) != t:
                gaps.append(f"index {i} is tracked by tables {owner[i]} and {t}")
    windows, replays, at = {}, [], {}
    for i in sorted(owner):
        if (w := _window(i, anchors, gaps)) is not None:
            windows[i] = w
            r, at[i] = _replay(i, *w, [x for x in swaps if x.index == i and w[0].pos < x.pos < w[1].pos], gaps)
            replays.append(r)

    if windows:
        lo, hi = min(w[0].pos for w in windows.values()), max(w[1].pos for w in windows.values())
        gaps += [f"line {k + 1}: VACUUM's failsafe ran (it skips index cleanup, so the census can't reconcile)" for k in range(lo + 1, hi)
                 if FAILSAFE.search(trace_lines[k])]

    def inside(x) -> bool:
        return x.index in windows and windows[x.index][0].pos < x.pos < windows[x.index][1].pos

    mine = [m for m in maints if inside(m)]
    for m in mine:  # each callback's observation is the replay's at its generation
        s, e = windows[m.index]
        if not s.generation <= m.generation <= e.generation:
            gaps.append(f"index {m.index} op {m.op} {m.phase}: generation {m.generation} lies outside the anchors")
        elif at[m.index].get(m.generation) != m.segments:
            gaps.append(f"index {m.index} op {m.op} {m.phase}: segments={m.segments} at generation {m.generation}, the replay has {at[m.index].get(m.generation)}")
    ops = _operations(mine, owner, gaps)
    _contributions([x for x in swaps if inside(x)], ops, gaps)
    _samples(samples, owner, windows, at, gaps)
    census, ambiguous = _census(tables, ops, gaps)
    if gaps:
        raise TraceGap("trace_gaps_detected: " + "; ".join(gaps))
    ordered = sorted(ops.values(), key=lambda x: x["start"].pos)
    return Accounting(replays, [_operation(x) for x in ordered if x["end"].phase == "end"], [_operation(x) for x in ordered if x["end"].phase == "abort"],
                      census, ambiguous)


PROGRESS = "SELECT count(*) FROM pg_stat_progress_vacuum WHERE relid = %s::regclass"
TRACKED = ("SELECT c.oid::bigint FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am a ON a.oid = c.relam "
           "WHERE i.indrelid = %s::regclass AND a.amname = 'bitbm25' ORDER BY 1")


def tracked_indexes(conn, table: str) -> tuple[int, tuple[int, ...]]:
    """The table's oid and its bitbm25 indexes' (R18 tracks every one)."""
    oid = int(conn.execute("SELECT %s::regclass::oid::bigint", [table]).fetchone()[0])
    return oid, tuple(int(r[0]) for r in conn.execute(TRACKED, [table]).fetchall())


def anchor(conn, table: str, indexes: tuple[int, ...], label: str, timeout_s: float = 120.0, poll_s: float = 0.5) -> Census:
    """R18's anchor of `table`, taken with every writer still: once no VACUUM of the table is in progress (pg_stat_progress_vacuum,
    polled up to `timeout_s`; one still running then is recorded, and the accounting refuses the anchor), each tracked index's
    `measure_anchor(index, label)` line, then the census, vacuum_count + autovacuum_count from pg_stat_all_tables after
    pg_stat_clear_snapshot(), and track_counts as read back."""
    deadline = time.monotonic() + timeout_s
    while (busy := bool(conn.execute(PROGRESS, [table]).fetchone()[0])) and time.monotonic() <= deadline:
        time.sleep(poll_s)
    for i in indexes:
        conn.execute("SELECT * FROM bitbm25.measure_anchor(%s::oid::regclass, %s)", [i, label])
    conn.execute("SELECT pg_stat_clear_snapshot()")
    vacuums = conn.execute("SELECT vacuum_count + autovacuum_count FROM pg_stat_all_tables WHERE relid = %s::regclass", [table]).fetchone()[0]
    track = conn.execute("SHOW track_counts").fetchone()[0]
    return Census(int(vacuums) if vacuums is not None else None, str(track), busy)


def trace_verdict(binary: str, have: set[str], server_log: str | None, log_text: str, samples: list[ManifestSample],
                  tables: dict[int, Tracked]) -> tuple[dict | None, dict]:
    """R18 on a measure run of a binary that traces swaps: the accounting's record, and the run's invalid entries (`trace_gaps`
    for a gap, `trace_ambiguous` for an interval to rerun). A binary that logs no anchors (head-m@T7) or a run without its server
    log can't be accounted, and says so: the trace is never skipped."""
    if "measure_anchor" not in have:
        return None, {"trace_gaps": f"{binary} logs no anchors (measure_anchor): R18's accounting can't be complete"}
    if not server_log:
        return None, {"trace_gaps": "no server log: the swap trace wasn't read"}
    try:
        acc = accounting(log_text.splitlines(), samples, tables)
    except TraceGap as e:
        return None, {"trace_gaps": str(e)}
    return acc.record(), ({"trace_ambiguous": "; ".join(acc.ambiguous)} if acc.ambiguous else {})


# ---- autovacuum from the server log ----

AV_DONE = re.compile(r'automatic (?:aggressive )?vacuum (?:to prevent wraparound )?of table "([^"]+)": index scans: (\d+)')
AV_ELAPSED = re.compile(r"elapsed: ([\d.]+) s")


def _entries(log_text: str) -> list[str]:
    """Log entries: a line not starting with whitespace and its continuation lines."""
    out: list[str] = []
    for line in log_text.splitlines():
        if line[:1].isspace() and out:
            out[-1] += "\n" + line
        else:
            out.append(line)
    return out


def _named(qualified: str, table: str) -> bool:
    parts = qualified.split(".")
    return parts[-1] == table or ".".join(parts[-2:]) == table


def autovacuum_runs(log_text: str, table: str) -> list[AutovacuumRun]:
    """`table`'s autovacuum runs in a PostgreSQL 18 log (log_autovacuum_min_duration = 0): each
    completed run's elapsed seconds and index scans, and each cancellation (`canceling autovacuum
    task` with its CONTEXT naming the table). Automatic analyzes aren't vacuums."""
    entries, out = _entries(log_text), []
    for i, e in enumerate(entries):
        if (m := AV_DONE.search(e)) and _named(m.group(1), table):
            el = AV_ELAPSED.search(e)
            out.append(AutovacuumRun("completed", float(el.group(1)) if el else None, int(m.group(2))))
        elif "canceling autovacuum task" in e:
            ctx = e + ("\n" + entries[i + 1] if i + 1 < len(entries) and "CONTEXT:" in entries[i + 1] else "")
            if (m := re.search(r'automatic vacuum of table "([^"]+)"', ctx)) and _named(m.group(1), table):
                out.append(AutovacuumRun("cancelled", None, None))
    return out


def autovacuum_summary(runs: list[AutovacuumRun]) -> dict:
    done = sorted(r.seconds for r in runs if r.kind == "completed" and r.seconds is not None)
    n = len(done)
    median = None if not n else done[n // 2] if n % 2 else (done[n // 2 - 1] + done[n // 2]) / 2
    return {"completed": sum(1 for r in runs if r.kind == "completed"), "cancelled": sum(1 for r in runs if r.kind == "cancelled"), "runs": len(runs),
            "total_s": float(sum(done)), "median_s": median}


def sampler_gaps(ticks: list[Tick], end_s: float | None = None) -> str | None:
    """The sampler's gaps (R28: they make the run invalid): no samples, two samples more than 1.5 x
    SAMPLE_S apart, or none within 1.5 x SAMPLE_S of the phase's start or end."""
    if not ticks:
        return "no sampler readings"
    gaps = [f"{a.t:.1f} s to {b.t:.1f} s" for a, b in itertools.pairwise(ticks) if b.t - a.t > 1.5 * SAMPLE_S]
    if ticks[0].t > 1.5 * SAMPLE_S:
        gaps.insert(0, f"start to {ticks[0].t:.1f} s")
    if end_s is not None and end_s - ticks[-1].t > 1.5 * SAMPLE_S:
        gaps.append(f"{ticks[-1].t:.1f} s to the end at {end_s:.1f} s")
    return "; ".join(gaps) or None


def standby_validity(ticks: list[Tick], caught_up: bool) -> str | None:
    """Why the standby rows are invalid, or None: no samples, a sample not streaming, a sampler
    gap, or no catch-up after the writers stopped."""
    if not ticks:
        return "no standby samples"
    for x in ticks:
        if not x.streaming:
            return f"the standby wasn't streaming at {x.t:.1f} s"
    for a, b in itertools.pairwise(ticks):
        if b.t - a.t > 1.5 * SAMPLE_S:
            return f"a sampler gap: {a.t:.1f} s to {b.t:.1f} s"
    if not caught_up:
        return "the standby didn't catch up after the writers stopped"
    return None


def waits_rows(events: list[WaitEvent]) -> dict:
    """R29's rows, one per path, never pooled: completion - release over the confirmed waiters
    (p50, p99, max); an unconfirmed waiter is invalid, and over 10% invalid makes the run invalid."""
    import numpy as np

    out = {}
    for path in WAIT_PATHS:
        mine = [e for e in events if e.path == path]
        ok = np.array([(e.completion - e.release) * 1000 for e in mine if e.confirmed])
        bad = sum(1 for e in mine if not e.confirmed)
        out[path] = {"events": len(mine), "invalid": bad, "run_invalid": bool(mine) and bad / len(mine) > 0.10, "p50_ms": _p(ok, 50),
                     "p99_ms": _p(ok, 99), "max_ms": float(ok.max()) if len(ok) else None}
    return out


# ---- observers outside the writers ----


def _index(table: str) -> str:
    return f"{table}_idx"


def _dir_bytes(path: str, match: str | None = None) -> int:
    import os

    total = 0
    for root, _dirs, files in os.walk(path):
        if match and match not in root:
            continue
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass  # a file removed while walking
    return total


def sample_tick(conn, table: str, t: float, have: set[str], data_dir: str | None = None, standby: bool = False) -> Tick:
    """One sampler reading, opening no segment (R18): the index's size, segment_count() and the
    manifest state where the binary has them, the cache and scratch bytes on disk, the census, and
    the standby's replay state."""
    idx = _index(table)
    size = int(conn.execute("SELECT pg_relation_size(%s::regclass)", [idx]).fetchone()[0])
    segs = int(conn.execute("SELECT bitbm25.segment_count(%s::regclass)", [idx]).fetchone()[0]) if "segment_count" in have else None
    gen = msegs = None
    if "measure_manifest_state" in have:
        st = _cols(conn.execute("SELECT * FROM bitbm25.measure_manifest_state(%s::regclass)", [idx]))
        gen, msegs = int(st["generation"]), int(st["segments"])
    vac = conn.execute("SELECT vacuum_count + autovacuum_count FROM pg_stat_user_tables WHERE relid = %s::regclass", [table]).fetchone()[0]
    cache = scratch = None
    if data_dir:
        import os

        cache = _dir_bytes(os.path.join(data_dir, "bitbm25_cache"))
        scratch = _dir_bytes(os.path.join(data_dir, "base", "pgsql_tmp"), ".bitbm25.")
    lag = lsn = streaming = None
    if standby:
        r = conn.execute("SELECT extract(epoch FROM replay_lag), replay_lsn::text, state = 'streaming' FROM pg_stat_replication LIMIT 1").fetchone()
        if r is not None:
            lag, lsn, streaming = (float(r[0]) if r[0] is not None else 0.0), r[1], bool(r[2])
        else:
            streaming = False
    return Tick(t, size, segs, gen, msegs, cache, scratch, int(vac) if vac is not None else None, lag, lsn, streaming)


def segment_total(conn, table: str, have: set[str]) -> int:
    """The index's segment count outside the measured window: segment_count() where the binary has
    it, else the manifest state (measure builds), else index_info's count."""
    idx = _index(table)
    if "segment_count" in have:
        return int(conn.execute("SELECT bitbm25.segment_count(%s::regclass)", [idx]).fetchone()[0])
    if "measure_manifest_state" in have:
        return int(_cols(conn.execute("SELECT * FROM bitbm25.measure_manifest_state(%s::regclass)", [idx]))["segments"])
    return int(conn.execute(INFO, [idx]).fetchone()[0]["segments"]["count"])


def debt(conn, table: str, have: set[str]) -> dict:
    """The debt left for cleanup, read once after the run and before any manual VACUUM."""
    idx = _index(table)
    out = {"segments": segment_total(conn, table, have)}
    info = conn.execute(INFO, [idx]).fetchone()[0]
    out["pending_bytes"] = int(info["pending"]["bytes"]) if isinstance(info, dict) else None
    out["dead_tuples"] = conn.execute("SELECT n_dead_tup FROM pg_stat_user_tables WHERE relid = %s::regclass", [table]).fetchone()[0]
    if "measure_page_accounting" in have:
        out["pages"] = _cols(conn.execute("SELECT * FROM bitbm25.measure_page_accounting(%s::regclass)", [idx]))
    return out


def reader_open(conn, have: set[str]) -> None:
    """Opens the reader's heap scope before its first query (R25, measure builds)."""
    if "measure_heap_scope" in have:
        conn.execute("SELECT * FROM bitbm25.measure_heap_scope(true)").fetchall()


def reader_after(conn, have: set[str]) -> dict:
    """What a reader reads after each query on its own connection (measure builds): its scope's
    (live, peak) and its pending counters."""
    out = {}
    if "measure_heap_scope" in have:
        out["heap"] = _cols(conn.execute("SELECT * FROM bitbm25.measure_heap_scope(false)"))
    if "measure_pending_counters" in have:
        out["pending"] = _cols(conn.execute("SELECT * FROM bitbm25.measure_pending_counters()"))
    return out


def literal_sql(sql: str, q: str) -> str:
    """`sql` with its one %s parameter as a SQL string literal (standard_conforming_strings on)."""
    if sql.count("%s") != 1:
        raise ValueError(f"one parameter expected in {sql!r}")
    return sql.replace("%s", "'" + q.replace("'", "''") + "'")


def _plan_nodes(plan):
    stack = [plan]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            if "Node Type" in x:
                yield x
            stack += [v for v in x.values() if isinstance(v, (list, dict))]


def sample_query(sc, have: set[str], table: str, sql: str, q: str, cls: str) -> dict:
    """One sampled query (1 in SAMPLE_EVERY), on the reader's sampling connection so the reader's
    own counters see only its own statements (R24): EXPLAIN (ANALYZE, FORMAT JSON) of it (the
    Gather and launched workers a parallel top-10 sample must show), and in measure builds its
    per-participant peaks through measure_pending_peaks, inside the sampling connection's scope
    (R25). Invalid: a parallel sample without Gather or Gather Merge or without a launched worker,
    or a participant's accounting incomplete."""
    text = literal_sql(sql, q)
    plan = sc.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + text).fetchone()[0]
    nodes = list(_plan_nodes(plan))
    gather = any(n["Node Type"] in ("Gather", "Gather Merge") for n in nodes)
    launched = sum(int(n.get("Workers Launched") or 0) for n in nodes)
    out = {"cls": cls, "gather": gather, "launched": launched, "peaks": None, "invalid": None}
    if "measure_pending_peaks" in have:
        cur = sc.execute("SELECT * FROM bitbm25.measure_pending_peaks(%s::regclass, %s)", [_index(table), text])
        cols = [d.name for d in cur.description]
        out["peaks"] = [dict(zip(cols, r)) for r in cur.fetchall()]
    if cls == "parallel_top10" and not gather:
        out["invalid"] = "no Gather or Gather Merge"
    elif cls == "parallel_top10" and launched == 0:
        out["invalid"] = "no worker launched"
    elif out["peaks"] is not None and not (out["peaks"] and all(p["complete"] for p in out["peaks"])):
        out["invalid"] = "incomplete accounting"
    return out


def count_after(conn, have: set[str]) -> dict:
    """A count reader's passes and corrections since its last read (R24: swapped to 0 on read)."""
    out = {}
    if "measure_count_passes" in have:
        out["passes"] = int(conn.execute("SELECT bitbm25.measure_count_passes()").fetchone()[0])
    if "measure_count_corrections" in have:
        out["corrections"] = int(conn.execute("SELECT bitbm25.measure_count_corrections()").fetchone()[0])
    return out


# R25 identifies a capture by (incarnation, generation, head, tail): measure_manifest_state gives
# them on both measure builds alike (W0m and head: the metapage's incarnation as an int8, the
# pending list's head and tail as ordinal << 16 | offset).
CAPTURE_FIELDS = ("incarnation", "generation", "head", "tail")


def capture(conn, table: str) -> tuple:
    """The capture a backend sees (R25), as CAPTURE_FIELDS (measure builds). A build whose
    measure_manifest_state lacks them is refused, never matched on fewer fields."""
    st = _cols(conn.execute("SELECT * FROM bitbm25.measure_manifest_state(%s::regclass)", [_index(table)]))
    if missing := [f for f in CAPTURE_FIELDS if f not in st]:
        raise RuntimeError(f"measure_manifest_state has no {', '.join(missing)}: a measure build from before R25's capture columns")
    return tuple(int(st[f]) for f in CAPTURE_FIELDS)


def reference(conn, have: set[str], table: str, at: tuple | None = None) -> dict | None:
    """R25's reference, in a fresh backend: the single-segment build over the capture `at`
    (CAPTURE_FIELDS), incomplete if the index is no longer at it; None: the metapage's own
    generation, head and tail (-1), so the writers must be paused."""
    if "measure_single_reference" not in have:
        return None
    _, generation, head, tail = at or (None, -1, -1, -1)
    return _cols(conn.execute("SELECT * FROM bitbm25.measure_single_reference(%s::regclass, %s, %s, %s)", [_index(table), generation, head, tail]))


def matched_reference(a, fresh, have: set[str], table: str, tries: int = 3) -> dict:
    """The reference at a quiesced, matched capture (R25), writers paused: backend `a` and the fresh
    backend read the same capture, the fresh one builds the reference at it, and `a` reads it
    unchanged after. A capture that moved (autovacuum) is read again, `tries` times; never matched
    is an invalid reference, never a guess."""
    for _ in range(tries):
        before = capture(a, table)
        if capture(fresh, table) != before:
            continue
        ref = reference(fresh, have, table, before)
        if capture(a, table) == before and ref and ref.get("complete"):
            return {"capture": dict(zip(CAPTURE_FIELDS, before, strict=True)), "reference": ref, "invalid": None}
    return {"capture": None, "reference": None, "invalid": f"the reference's capture never matched in {tries} tries"}


def mappings(conn, have: set[str], table: str) -> dict | None:
    """The backend's mapped cache storage, unlinked files included (C18), where the binary has it."""
    if "measure_mappings" not in have:
        return None
    return _cols(conn.execute("SELECT * FROM bitbm25.measure_mappings(%s::regclass)", [_index(table)]))


# ---- the run ----

W0_KINDS = ("w0", "w0m")
T9_KINDS = ("t9",)  # Task 9's binary (the per-task release check's baseline): pending_analyzed, no merge_on_insert


def switch_options(binary: str, tuple_: tuples.Tuple) -> list[str]:
    """The tuple's switches as the binary's index options: none on W0 (which has neither switch and
    refuses a tuple with one on), `pending_analyzed` alone on a Task 9 binary (it lacks the
    `merge_on_insert` reloption, so a tuple with merge on is refused and merge off is the absence),
    both on head."""
    if binary in W0_KINDS:
        if tuple_.analyzed or tuple_.merge:
            raise ValueError(f"{binary} has no pending_analyzed or merge_on_insert: tuple {tuples.name_of(tuple_)} can't run on it")
        return []
    if binary in T9_KINDS:
        if tuple_.merge:
            raise ValueError(f"{binary} has no merge_on_insert: tuple {tuples.name_of(tuple_)} can't run on it")
        return [f"pending_analyzed = {str(tuple_.analyzed).lower()}"]
    return [f"pending_analyzed = {str(tuple_.analyzed).lower()}", f"merge_on_insert = {str(tuple_.merge).lower()}"]


def index_ddl(table: str, index_options: str | None, tuple_: tuples.Tuple | None, binary: str, partition_by: str | None = None) -> str:
    """The run's index: optionless when `index_options` is None (the default as shipped), else the
    options and the tuple's index settings. W0 binaries take only the threshold; their tuple must
    have a and m off (W0 has neither switch)."""
    opts = []
    if index_options is not None:
        opts += [x.strip() for x in index_options.split(",") if x.strip()]
    if tuple_ is not None:
        switches = switch_options(binary, tuple_)
        opts.append(f"max_mutable_segment_size = {tuples.threshold_bytes(tuple_)}")
        opts += switches
    if partition_by:
        opts.append(f"partition_by = '{partition_by}'")
    with_ = f" WITH ({', '.join(opts)})" if opts else ""
    return f"CREATE INDEX {_index(table)} ON {table} USING bitbm25 (body{', ' + partition_by if partition_by else ''}){with_}"


PSS_LOADED = "SELECT 'pg_stat_statements' = ANY(string_to_array(replace(current_setting('shared_preload_libraries'), ' ', ''), ','))"


def _pss(conn) -> bool:
    return bool(conn.execute(PSS_LOADED).fetchone()[0])


def plan_time_mean(conn) -> float | None:
    """The readers' statements' mean planning ms since the reset (pg_stat_statements, with
    track_planning on); None when the library isn't loaded or nothing was planned."""
    if not _pss(conn):
        return None
    total, plans = conn.execute("SELECT sum(total_plan_time), sum(plans) FROM pg_stat_statements WHERE query LIKE '%==>%'").fetchone()
    return float(total) / plans if plans else None


def table_ddl(table: str, partition_by: str | None = None) -> str:
    """The run's table; partitioned, a declared int `grp` (the index covers it) spreading every
    row, the writers' too, over 8 key ranges."""
    grp = f", {partition_by} int GENERATED ALWAYS AS ((id % 8)::int) STORED" if partition_by else ""
    return f"CREATE TABLE {table} (id bigint PRIMARY KEY, body text{grp})"


def _conninfo(tuple_: tuples.Tuple | None) -> dict:
    return {"options": f"-c bitbm25.enable_pending_reuse={'on' if tuple_.reuse else 'off'}"} if tuple_ is not None else {}


def _connect_as(dsn: str, name: str, tuple_):
    import psycopg

    c = psycopg.connect(dsn, autocommit=True, prepare_threshold=None, application_name=name, **_conninfo(tuple_))
    c.execute("SET statement_timeout = 0")
    return c


TUPLE_OPTIONS = ("pending_analyzed", "merge_on_insert", "max_mutable_segment_size")


def settings_read_back(conn, table: str, binary: str = "head@T7", index: str | None = None) -> list[tuple[str, str]]:
    """The settings as the evidence keys them: bitbm25's GUCs, the index's reloptions, and the
    effective threshold from index_info. An option the index doesn't set reads back "default"
    (W0 has no pending_analyzed or merge_on_insert), and an index setting none of the tuple's
    options reads back ("optionless", "true"); the evidence resolves "default" with the binary's
    compiled defaults (tuples.Evidence)."""
    idx = index or _index(table)
    out = dict(conn.execute("SELECT name, setting FROM pg_settings WHERE name LIKE 'bitbm25.%'").fetchall())
    rel = conn.execute("SELECT coalesce(reloptions, '{}') FROM pg_class WHERE oid = %s::regclass", [idx]).fetchone()[0]
    explicit = dict(o.partition("=")[::2] for o in rel)
    out |= explicit
    if binary not in W0_KINDS:
        for k in ("pending_analyzed",) if binary in T9_KINDS else ("pending_analyzed", "merge_on_insert"):
            out.setdefault(k, "default")
    out["max_mutable_segment_size"] = str(conn.execute(INFO, [idx]).fetchone()[0]["pending"]["max_mutable_segment_size"])
    if not any(k in explicit for k in TUPLE_OPTIONS):
        out["optionless"] = "true"
    return sorted(out.items())


def _reader_sql(cls: str, table: str) -> str:
    return {"top10": TOP10, "parallel_top10": TOP10, "count": COUNT, "aggregate": AGG}[cls].format(t=table)


def _explain_counts(conn, sql: str, q: str) -> int:
    plan = conn.execute("EXPLAIN (FORMAT JSON) " + sql, [q]).fetchone()[0]
    return json.dumps(plan).count("bitbm25 count")


PARALLEL = ("max_parallel_workers_per_gather = 2", "parallel_setup_cost = 0", "parallel_tuple_cost = 0", "min_parallel_index_scan_size = 0")
PARALLEL_HEAD = ("bitbm25.max_parallel_workers = 2", "bitbm25.parallel_min_matches = 0")  # Task 4's controls (W0 has neither)


def reader_settings(c, cls: str, binary: str) -> None:
    """A parallel top-10 reader's settings: PostgreSQL's parallel costs and, on head, Task 4's
    parallel controls; on both the reader's connection and its sampling connection."""
    if cls == "parallel_top10":
        for x in PARALLEL + (() if binary in W0_KINDS else PARALLEL_HEAD):
            c.execute("SET " + x)


SAMPLE_BACKLOG = 64  # statements a reader's sampler may hold queued; one offered beyond is skipped


class _Sampler:
    """A reader's sampler (R24, R25): its own thread and its own connection `sc`, so a sample never
    runs on the reader's clock or its connection. The reader offers every SAMPLE_EVERY-th statement
    without waiting and the sampler runs them in order, but only while the run lasts (`stop`, or
    the reader's end): a sample never runs against the index after the write phase. A sample that
    doesn't run is skipped: offered with SAMPLE_BACKLOG already queued (the sampler fell behind) or
    still queued when the run ended, except the final offer, which no sampler could run once the
    run ends without a drain: that one isn't counted as offered. Samples are skipped exactly when
    they're slow, at the run's largest pending state, so any skip makes the run invalid (S1)."""

    BEHIND = "skipped: the sampler was behind"
    ENDED = "skipped: not started before the run ended"

    def __init__(self, sc, have: set[str], table: str, sql: str, cls: str, out: dict, stop=None):
        self.sc, self.have, self.table, self.sql, self.cls, self.out, self.stop = sc, have, table, sql, cls, out, stop
        self.q: queue.Queue = queue.Queue(maxsize=SAMPLE_BACKLOG)
        self.lock = threading.Lock()  # the reader's thread counts skips, this one samples
        self.ended = threading.Event()
        self.offers = 0  # offers made, numbered from 1 (the reader's thread)
        self.unstarted: list[int] = []  # offers still queued when the run ended, never run
        self.error: Exception | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _count(self, invalid: str | None, peaks=None) -> None:
        with self.lock:
            out = self.out
            out["samples"] += 1
            if invalid:
                out["invalid_samples"] += 1
                out["sample_reasons"][invalid] = out["sample_reasons"].get(invalid, 0) + 1
            if invalid in (self.BEHIND, self.ENDED):
                out["samples_skipped"] += 1
            if peaks is not None:
                out["peaks"].append(peaks)

    def offer(self, q: str) -> None:
        if self.error is not None:
            return
        self.offers += 1
        try:
            self.q.put_nowait((self.offers, q))
        except queue.Full:
            self._count(self.BEHIND)

    def idle(self) -> None:
        """Returns once no sample is queued or running (the reader's pause)."""
        self.q.join()

    def close(self) -> None:
        """Ends the run's sampling: what is still queued is skipped, not run, but the final offer
        isn't counted at all."""
        self.ended.set()
        self.q.put(None)
        self.thread.join()
        for n in self.unstarted:
            if n != self.offers:
                self._count(self.ENDED)
        if self.error is not None:
            raise RuntimeError(f"sampler: {self.error!r}") from self.error

    def _run(self) -> None:
        while True:
            item = self.q.get()
            try:
                if item is None:
                    return
                n, q = item
                if self.ended.is_set() or (self.stop is not None and self.stop.is_set()):
                    self.unstarted.append(n)  # counted by close(), once the final offer is known
                elif self.error is None:
                    got = sample_query(self.sc, self.have, self.table, self.sql, q, self.cls)
                    self._count(got["invalid"], got["peaks"])
            except Exception as e:  # noqa: BLE001 - raised by close()
                self.error = e
            finally:
                self.q.task_done()


def sampled(cls: str, have: set[str]) -> bool:
    """Whether a reader class is sampled: a parallel top-10 always (its Gather and launched workers),
    every class in measure builds (per-participant peaks, R25). Other release readers aren't."""
    return cls == "parallel_top10" or "measure_pending_peaks" in have


def _hold(pause, resume, paused, stop) -> float:
    """Idles at the driver's quiesced point (R25) until resumed; counted in `paused` meanwhile.
    Returns the seconds held."""
    held = time.perf_counter()
    with paused.get_lock():
        paused.value += 1
    while not resume.wait(0.05) and not stop.is_set():
        pass
    with paused.get_lock():
        paused.value -= 1
    return time.perf_counter() - held


def _equal_reader(c, k: int, table: str, work, go_wall: float, stop, sc=None) -> dict:
    """A reader of the equal-work run (R24, R25): its class's statement back to back until `stop`;
    its footprint after connecting and its EXPLAIN, and its lifetime peak at the end (release row);
    cpu at connect, after warm-up and at the end; in measure builds its heap scope across the whole
    sequence. A sampled class (`sampled`) offers every SAMPLE_EVERY-th statement to its sampler, a
    thread with its own connection `sc` (_Sampler), so samples stay off the reader's clock and the
    pass counter a count reader reads after each statement on its own connection counts only that
    statement (R24). Count readers drain the counter after warm-up and after a failed statement.
    At the driver's quiesced point (`work["pause"]`) the reader waits for its sampler to go idle,
    then holds; both are `paused_s`, outside its clock."""
    from . import footprint

    cls, qs, have, warmup = work["cls"], work["qs"], work["have"], work.get("warmup", 20)
    pause, resume, paused = work.get("pause") or (None, None, None)
    sql = _reader_sql(cls, table)
    pid = int(c.execute("SELECT pg_backend_pid()").fetchone()[0])
    out = {"cls": cls, "k": k, "pid": pid, "lat": [], "errors": 0, "retries": 0, "corrections": 0, "zero_passes": 0, "heap": [], "peaks": [],
           "pending": [], "samples": 0, "invalid_samples": 0, "samples_skipped": 0, "sample_reasons": {}, "paused_s": 0.0,
           "cpu_ns": [footprint.cpu_ns(pid)]}
    reader_settings(c, cls, work.get("binary", "w0"))
    counted = cls in ("count", "aggregate")
    if counted and (n := _explain_counts(c, sql, qs[0])) != 1:
        raise RuntimeError(f"a {cls} reader's statement runs {n} bitbm25 count nodes, not exactly one (R24)")
    c.execute("EXPLAIN " + sql, [qs[0]]).fetchall()
    out["footprint_baseline"] = footprint.footprint(pid)[0]
    reader_open(c, have)
    sampler = None
    if sc is not None and sampled(cls, have):
        reader_settings(sc, cls, work.get("binary", "w0"))
        reader_open(sc, have)
        sampler = _Sampler(sc, have, table, sql, cls, out, stop)
    i = k
    for _ in range(warmup):
        c.execute(sql, [qs[i % len(qs)]]).fetchall()
        i += 7
    if counted:
        count_after(c, have)  # drained after warm-up
    out["cpu_ns"].append(footprint.cpu_ns(pid))
    n = 0
    try:
        while not stop.is_set():
            if pause is not None and pause.is_set():  # waiting for the sampler, then the hold: both off the clock
                t0 = time.perf_counter()
                if sampler is not None:
                    sampler.idle()
                _hold(pause, resume, paused, stop)
                out["paused_s"] += time.perf_counter() - t0
                continue
            q = qs[i % len(qs)]
            i += 7
            n += 1
            s = time.perf_counter()
            try:
                c.execute(sql, [q]).fetchall()
            except Exception:  # noqa: BLE001 - a read error is a count row (R28), not a crash
                out["errors"] += 1
                if counted:
                    count_after(c, have)  # the failed statement's passes go with it, not into the next statement's
                continue
            out["lat"].append((time.time() - go_wall, (time.perf_counter() - s) * 1000))
            if counted and "measure_count_passes" in have:
                got = count_after(c, have)
                if got["passes"] == 0:
                    out["zero_passes"] += 1
                out["retries"] += max(0, got["passes"] - 1)
                out["corrections"] += got.get("corrections", 0)
            after = reader_after(c, have)
            if "heap" in after:
                out["heap"].append(after["heap"])
            if "pending" in after:
                out["pending"].append(after["pending"])
            if sampler is not None and n % SAMPLE_EVERY == 0:
                sampler.offer(q)
    finally:
        if sampler is not None:
            sampler.close()
    out["cpu_ns"].append(footprint.cpu_ns(pid))
    out["footprint_peak"] = footprint.footprint(pid)[1]
    out["mappings"] = mappings(c, have, table)
    return out


def _standby_reader(c, k: int, table: str, work, go_wall: float, stop) -> dict:
    """A standby reader: top-10 statements on the standby, each 40001 retried until it completes
    (each retry counted), exposure in standby query seconds, the quiesced point's hold excluded."""
    import psycopg

    qs, sql = work["qs"], TOP10.format(t=table)
    pause, resume, paused = work.get("pause") or (None, None, None)
    out, i, t0 = {"lat": [], "retries": 0, "paused_s": 0.0}, k, time.perf_counter()
    while not stop.is_set():
        if pause is not None and pause.is_set():  # the quiesced point: no exposure while held
            out["paused_s"] += _hold(pause, resume, paused, stop)
            continue
        q = qs[i % len(qs)]
        i += 7
        s = time.perf_counter()
        while True:
            try:
                c.execute(sql, [q]).fetchall()
                break
            except psycopg.errors.SerializationFailure:
                out["retries"] += 1
        out["lat"].append((time.time() - go_wall, (time.perf_counter() - s) * 1000))
    out["exposure_s"] = time.perf_counter() - t0 - out["paused_s"]
    return out


def _eq_client(role: str, k: int, dsn: str, table: str, work, tuple_, ready, go, go_wall, stop, finished, results):
    """One client process of the equal-work run; a writer counts itself finished after its share.
    A reader also holds its sampler's connection (R24)."""
    import contextlib

    try:
        with _connect_as(dsn, f"{role}{k}", tuple_) as c, contextlib.ExitStack() as more:
            sc = more.enter_context(_connect_as(dsn, f"sampler{k}", tuple_)) if role == "reader" and sampled(work["cls"], work["have"]) else None
            ready.put(None)
            go.wait()
            if role == "reader":
                out = _equal_reader(c, k, table, work, go_wall.value, stop, sc)
            else:
                out = {"writer": _equal_writer, "standby": _standby_reader}[role](c, k, table, work, go_wall.value, stop)
        if role == "writer":
            with finished.get_lock():
                finished.value += 1
        results.put((role, k, out, None))
    except Exception as e:  # noqa: BLE001 - the parent raises it
        stop.set()
        ready.put(f"{role} {k}: {e!r}")
        results.put((role, k, None, f"{role} {k}: {e!r}"))


def _tick_sampler(dsn: str, table: str, go_wall: float, stop, out: list[Tick], have, data_dir, standby: bool, errors: list):
    try:
        with _connect(dsn, "sampler") as c:
            k = 0
            while True:
                out.append(sample_tick(c, table, time.time() - go_wall, have, data_dir, standby))
                k += 1
                if stop.wait(max(0.0, go_wall + k * SAMPLE_S - time.time())):
                    break
            out.append(sample_tick(c, table, time.time() - go_wall, have, data_dir, standby))
    except Exception as e:  # noqa: BLE001 - the run raises it
        errors.append(f"sampler: {e!r}")
        stop.set()


def _readers_only(dsn: str, table: str, seconds: float, readers: int, qs: list[str], tuple_) -> float:
    """G1's reference: `readers` top-10 readers alone for `seconds`; their QPS."""
    stop, n = threading.Event(), [0] * readers

    def go(k):
        with _connect_as(dsn, f"reference{k}", tuple_) as c:
            sql, i = TOP10.format(t=table), k
            while not stop.is_set():
                c.execute(sql, [qs[i % len(qs)]]).fetchall()
                n[k] += 1
                i += 7

    ts = [threading.Thread(target=go, args=(k,), daemon=True) for k in range(readers)]
    for t in ts:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in ts:
        t.join()
    return sum(n) / seconds


def run(dsn: str, *, work_rows: int = 960_000, max_seconds: int = 900, writers: int = 8, rate: int = 200, mix: Mix | None = None, rows: int = 500_000,
        batch: int = 10, churn: float = 0.1, seed: int = 0, table: str = "writes_docs", index_options: str | None = ", tokenizer = 'whitespace'",
        tuple_: tuples.Tuple | None = None, partition_by: str | None = None, standby_dsn: str | None = None, standby_readers: int = 0,
        server_log: str | None = None, build: str = "release", binary: str = "w0", reference_seconds: float = 60.0) -> dict:
    """The write-path gates' equal-work run on the server at `dsn` (its binary `binary`, a key of
    `tuples.OBSERVERS`; `build` "measure" for W0m and head-m): a fresh table of `rows` rows and its
    index (`index_ddl`), G1's readers-alone reference, then the writers' `work_rows` with `mix`'s
    readers and the sampler, WAL attributed between the phase's insert positions, the debt and
    autovacuum read before a manual VACUUM, and R18's accounting where the trace is on: its anchors
    taken before the writers start and after every client has exited, with no VACUUM of the table in
    progress. Returns the run's numbers, its validity and its settings read back."""
    import multiprocessing as mp

    from . import corpus, walattr

    mix = mix or Mix()
    have = tuples.OBSERVERS[binary]
    traced = build == "measure" and "trace_swaps" in have
    anchored = traced and "measure_anchor" in have
    if (build == "measure") != (binary in ("w0m",) or binary.startswith("head-m")):
        raise ValueError(f"build {build!r} doesn't match binary {binary!r}")
    shares(work_rows, writers, batch)
    ddl = index_ddl(table, index_options, tuple_, binary, partition_by)
    with _connect_as(dsn, "setup", tuple_) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_bitbm25")
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_walinspect")
        if _pss(c):
            c.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        c.execute(f"DROP TABLE IF EXISTS {table}")
        c.execute(table_ddl(table, partition_by))
        for k, at in enumerate(range(0, rows, CHUNK)):
            docs = corpus.synthetic(min(CHUNK, rows - at), seed=seed * 1000 + k)
            with c.cursor().copy(f"COPY {table} (id, body) FROM STDIN") as cp:
                for i, d in enumerate(docs):
                    cp.write_row((at + i, d))
        t = time.perf_counter()
        c.execute(ddl)
        built = time.perf_counter() - t
        c.execute(f"VACUUM ANALYZE {table}")
        settings = settings_read_back(c, table, binary)
        data_dir = c.execute("SHOW data_directory").fetchone()[0]
        fsync = c.execute("SHOW fsync").fetchone()[0] == "on"
        after_build = segment_total(c, table, have)
        loc = walattr.locator(c, _index(table))
    qs = queries(seed=seed)
    reference_qps = _readers_only(dsn, table, reference_seconds, max(1, mix.top10), qs, tuple_) if reference_seconds else None
    log_at = _log_size(server_log)

    ctx = mp.get_context("spawn")
    ready, results = ctx.Queue(), ctx.Queue()
    go, stop, go_wall, finished = ctx.Event(), ctx.Event(), ctx.Value("d", 0.0), ctx.Value("i", 0)
    pause, resume, paused, rpaused = ctx.Event(), ctx.Event(), ctx.Value("i", 0), ctx.Value("i", 0)
    cfg = {"writers": writers, "rows": rows, "batch": batch, "churn": churn, "seed": seed, "rate": rate, "share": work_rows // writers, "have": have}
    pools = [corpus.synthetic(POOL, seed=seed * 1000 + 500 + w) for w in range(writers)]
    roles = [("writer", w, (cfg, pools[w], (pause, resume, paused))) for w in range(writers)]
    held = (pause, resume, rpaused)  # readers hold at the quiesced point too (R25), off their clocks
    roles += [("reader", k, {"cls": cls, "qs": qs, "have": have, "binary": binary, "pause": held}) for k, cls in enumerate(mix.classes())]
    roles += [("standby", k, {"qs": qs, "pause": held}) for k in range(standby_readers if standby_dsn else 0)]
    procs = [ctx.Process(target=_eq_client, args=(role, k, standby_dsn if role == "standby" else dsn, table, work, tuple_, ready, go, go_wall, stop,
                                                  finished, results), daemon=True) for role, k, work in roles]
    for p in procs:
        p.start()
    errors = [e for e in (ready.get(timeout=300) for _ in procs) if e]
    ticks: list[Tick] = []
    sampled: list[str] = []
    completed, end_s, start_lsn, end_lsn = False, 0.0, None, None
    quiesced = {"capture": None, "reference": None, "invalid": None, "pause_s": 0.0}
    table_oid, indexes, index_oid, census = None, (), None, {}
    if not errors:
        if anchored:  # R18's start anchor: no client has begun
            with _connect(dsn, "anchor") as c:
                table_oid, indexes = tracked_indexes(c, table)
                index_oid = int(c.execute("SELECT %s::regclass::oid::bigint", [_index(table)]).fetchone()[0])
                census["start"] = anchor(c, table, indexes, "start")
        with _connect(dsn, "wal") as c:
            if _pss(c):
                c.execute("SELECT pg_stat_statements_reset()")
            start_lsn = walattr.phase_bounds(c)
        go_wall.value = time.time()
        sampler = threading.Thread(target=_tick_sampler, args=(dsn, table, go_wall.value, stop, ticks, have, data_dir, bool(standby_dsn), sampled), daemon=True)
        sampler.start()
        go.set()
        if "measure_single_reference" in have:  # R25's reference, at the write phase's midpoint, writers paused
            quiesced = quiesce(dsn, table, have, tuple_, (pause, resume, paused), lambda: finished.value, writers, stop,
                               at_s=cfg["share"] / rate / 2, go_wall=go_wall.value, readers=(rpaused, len(roles) - writers))
        completed = wait_writers(lambda: finished.value, writers, stop, max(0.0, max_seconds - (time.time() - go_wall.value)))
        end_s = time.time() - go_wall.value
        with _connect(dsn, "wal") as c:
            end_lsn = walattr.phase_bounds(c)
        sampler.join()
    stop.set()
    go.set()
    got = [results.get(timeout=600) for _ in procs]
    for p in procs:
        p.join()
    errors += [e for _, _, _, e in got if e] + sampled
    if errors:
        raise RuntimeError("write benchmark: " + "; ".join(dict.fromkeys(errors)))
    if anchored:  # R18's end anchor: every client has exited, the sampler's last reading taken
        with _connect(dsn, "anchor") as c:
            census["end"] = anchor(c, table, indexes, "end")
    txns = [Txn(*x) for r, _, out, _ in got if r == "writer" for x in out]
    readers_out = [out for r, _, out, _ in got if r == "reader"]
    standby_out = [out for r, _, out, _ in got if r == "standby"]
    query_qps = reader_qps([o for o in readers_out if o["cls"] == "top10"], end_s)
    invalid = {}
    with _connect(dsn, "after") as c:
        walattr.drain(c, end_lsn)
        if not walattr.retained(c, start_lsn):
            invalid["wal_not_retained"] = True
        wal = walattr.index_wal_on(c, start_lsn, end_lsn, *loc)
        plan_ms = plan_time_mean(c)
        caught_up = None
        if standby_dsn:
            caught_up = _caught_up(c, end_lsn)
        owed = debt(c, table, have)
        log_text = _log_since(server_log, log_at)
        av = autovacuum_runs(log_text, table) if server_log else None
        c.execute(f"VACUUM {table}")
        size_after = int(c.execute("SELECT pg_relation_size(%s::regclass)", [_index(table)]).fetchone()[0])
    ref = quiesced["reference"]
    if quiesced["invalid"]:
        invalid["reference"] = quiesced["invalid"]
    if (gaps := sampler_gaps(ticks, end_s)) is not None:
        invalid["sampler_gaps"] = gaps
    samples = sample_summary(readers_out)
    if samples["skipped"]:
        invalid["samples_skipped"] = samples["skipped"]
    if samples["fraction"] is not None and samples["fraction"] > 0.10:
        invalid["invalid_samples"] = samples["fraction"]
    trace = None
    if traced:
        manifest = [ManifestSample(index_oid, x.generation, x.manifest_segments) for x in ticks if x.generation is not None] if anchored else []
        tracked = {table_oid: Tracked(indexes, census.get("start"), census.get("end"))} if anchored else {}
        trace, bad = trace_verdict(binary, have, server_log, log_text, manifest, tracked)
        invalid.update(bad)
    if not completed:
        invalid["incomplete"] = True
    standby = None
    if standby_dsn:
        why = standby_validity(ticks, caught_up is not None)
        if why:
            invalid["standby_invalid"] = why
        lags = [x.replay_lag for x in ticks if x.replay_lag is not None]
        slat = [ms for o in standby_out for _, ms in o["lat"]]
        standby = {"lag_p99_s": _p(lags, 99), "query_p99_s": (_p(slat, 99) or 0) / 1000 if slat else None, "caught_up": caught_up is not None,
                   "catchup_s": caught_up,
                   "retries_40001": sum(o["retries"] for o in standby_out), "query_seconds": sum(o["exposure_s"] for o in standby_out)}
    plan = {"work_rows": work_rows, "writers": writers, "batch": batch, "rate": rate, "max_seconds": max_seconds}
    pause_s = quiesced["pause_s"]
    out = verdicts(txns, plan=plan, end_s=end_s - pause_s, query_qps=query_qps, reference_qps=reference_qps, ticks=ticks)
    out.update({
        "command": "writes", "positions": bool(re.search(r"positions\s*=\s*(true|on)", ddl)), "samples": samples,
        "quiesced": {k: v for k, v in quiesced.items() if k != "reference"},
        "binary": binary, "build": build, "tuple": dataclasses.asdict(tuple_) if tuple_ else None, "index": ddl, "settings": settings,
        "build_s": built, "end_s": end_s, "completed": completed, "invalid": invalid, "wal": dataclasses.asdict(wal),
        "wal_per_row": wal.index_bytes / out["rows"] if out["rows"] else None, "all_wal_per_row": wal.all_bytes / out["rows"] if out["rows"] else None,
        "debt": owed, "segments_after_build": after_build, "size_after_vacuum": size_after,
        "autovacuum": autovacuum_summary(av) if av is not None else None, "standby": standby, "reference": ref, "trace": trace,
        "readers": _reader_rows(readers_out, end_s), "ticks": [x._asdict() for x in ticks], "query_qps": query_qps, "reference_qps": reference_qps,
        "plan_time_mean_ms": plan_ms, "fsync": fsync, "merge_counters": merge_counters([x.merges for x in txns]),
        "observers": sorted(have), "plan": plan, "mix": dataclasses.asdict(mix),
    })
    return out


def reader_qps(readers_out: list[dict], end_s: float) -> float | None:
    """Readers' statements per second, each on its own clock: the phase less its hold at the
    quiesced point."""
    if not readers_out or not end_s:
        return None
    return sum(len(o["lat"]) / (end_s - o.get("paused_s", 0.0)) for o in readers_out)


def sample_summary(readers_out: list[dict]) -> dict:
    """The run's sampled queries (sample_query): how many were offered (the final offer, never run,
    left out), how many invalid and why, a skipped sample (_Sampler) counting as invalid. Any skip
    makes the run invalid, and so does over 10% invalid (R25, the parallel top-10 check)."""
    total, bad = sum(o["samples"] for o in readers_out), sum(o["invalid_samples"] for o in readers_out)
    reasons: dict[str, int] = {}
    for o in readers_out:
        for k, n in o["sample_reasons"].items():
            reasons[k] = reasons.get(k, 0) + n
    return {"total": total, "invalid": bad, "fraction": bad / total if total else None, "reasons": reasons,
            "skipped": sum(o.get("samples_skipped", 0) for o in readers_out)}


def _reader_rows(readers_out: list[dict], end_s: float) -> dict:
    """Per reader class: QPS, p99, read errors, count retries per statement, footprint deltas, cpu."""
    out = {}
    for cls in sorted({o["cls"] for o in readers_out}):
        mine = [o for o in readers_out if o["cls"] == cls]
        lat = [ms for o in mine for _, ms in o["lat"]]
        n = len(lat)
        out[cls] = {
            "statements": n, "qps": reader_qps(mine, end_s), "p99_ms": _p(lat, 99), "errors": sum(o["errors"] for o in mine),
            "retries": sum(o["retries"] for o in mine), "corrections": sum(o["corrections"] for o in mine), "zero_passes": sum(o["zero_passes"] for o in mine),
            "footprint_delta": [o["footprint_peak"] - o["footprint_baseline"] for o in mine],
            "cpu_ns": [o["cpu_ns"][-1] - o["cpu_ns"][1] for o in mine],
            "heap_peak_max": max((h["peak"] for o in mine for h in o["heap"]), default=None),
            "heap_live_max": max((h["live"] for o in mine for h in o["heap"]), default=None),
            "peaks": [p for o in mine for p in o["peaks"]], "mappings": [o["mappings"] for o in mine if o["mappings"] is not None],
        }
    return out


def _caught_up(conn, end_lsn: str, timeout_s: float = 120.0) -> float | None:
    """The standby's catch-up: seconds until it replayed past `end_lsn`, or None if it didn't."""
    t0 = time.monotonic()
    while time.monotonic() < t0 + timeout_s:
        r = conn.execute("SELECT replay_lsn >= %s::pg_lsn FROM pg_stat_replication LIMIT 1", [end_lsn]).fetchone()
        if r and r[0]:
            return time.monotonic() - t0
        time.sleep(0.2)
    return None


def quiesce(dsn: str, table: str, have: set[str], tuple_, ctl, finished, writers: int, stop, *, at_s: float, go_wall: float,
            timeout_s: float = 60.0, readers: tuple = (None, 0)) -> dict:
    """R25's quiesced point: at `at_s` into the write phase the writers pause between transactions
    and the readers between statements (`readers`: their paused count and number), the reference
    is built at a capture two backends read alike (matched_reference), and all resume, the
    writers' schedules shifted by the pause and the readers' clocks excluding it. Returns the
    capture, the reference, the pause's seconds and why the reference is invalid, if it is."""
    pause, resume, paused = ctl
    rpaused, nreaders = readers
    out = {"capture": None, "reference": None, "invalid": None, "pause_s": 0.0}
    if stop.wait(max(0.0, go_wall + at_s - time.time())):
        out["invalid"] = "the run stopped before its quiesced point"
        return out
    t0 = time.time()
    pause.set()
    try:
        deadline = time.monotonic() + timeout_s
        while paused.value + finished() < writers or (rpaused is not None and rpaused.value < nreaders):
            if time.monotonic() > deadline or stop.is_set():
                out["invalid"] = "the writers and readers never all paused"
                return out
            time.sleep(0.01)
        with _connect_as(dsn, "capture", tuple_) as a, _connect_as(dsn, "reference", tuple_) as fresh:
            out.update(matched_reference(a, fresh, have, table))
    finally:
        pause.clear()
        resume.set()
        out["pause_s"] = time.time() - t0
    return out


def _log_size(path: str | None) -> int:
    import os

    return os.path.getsize(path) if path and os.path.exists(path) else 0


def _log_since(path: str | None, at: int) -> str:
    if not path:
        return ""
    with open(path, "rb") as f:
        f.seek(at)
        return f.read().decode("utf-8", "replace")


# ---- --pg-search-docker: pg_search beside ours in one container (lead decisions 22 and 25, D6) ----

SETTING = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?")
PARADEDB = "pg_search-0.28.4"  # competitors.ENGINES'


def _lit(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def _save(path: str | None, out: dict) -> str:
    text = json.dumps(out, indent=2, default=str)
    if path:
        with open(path, "w") as f:
            f.write(text + "\n")
    return text


@dataclass(frozen=True)
class Side:
    """One of the comparison's sides: an engine, its index's options and its database's settings."""

    name: str
    engine: str
    index_options: str = ""
    settings: dict = dataclasses.field(default_factory=dict)
    theirs: str | None = None  # pg_search's index options; None: paradedb_index's own

    def index(self, table: str) -> str:
        from .engines import postgres

        return bitbm25_index(table, self.index_options) if self.engine == "bitbm25" else (
            postgres.paradedb_index(table, f"{table}_idx", *([] if self.theirs is None else [self.theirs])))


SIDES = (
    # (with positions, as pg_search's index has them, which answers phrases: without, ours would write less)
    Side("pg_bitbm25, default settings with positions", "bitbm25", ", positions = true"),
    Side("pg_bitbm25, pending_analyzed and pending reuse", "bitbm25", ", positions = true, pending_analyzed = on", {"bitbm25.enable_pending_reuse": "on"}),
    Side("ParadeDB, the image's parallel workers", "pg_search"),
    Side("ParadeDB, no parallel workers", "pg_search", settings={"max_parallel_workers_per_gather": "0"}),
)
_REUSE = {"bitbm25.enable_pending_reuse": "on"}
OUR_SIDES = (  # --defaults: what each pending-list setting changes, against the first side
    Side("neither", "bitbm25", ", positions = true, pending_analyzed = off", {"bitbm25.enable_pending_reuse": "off"}),
    Side("pending_analyzed", "bitbm25", ", positions = true, pending_analyzed = on", {"bitbm25.enable_pending_reuse": "off"}),
    Side("pending reuse", "bitbm25", ", positions = true, pending_analyzed = off", _REUSE),
    Side("both", "bitbm25", ", positions = true, pending_analyzed = on", _REUSE),
)
FRESH = Side("pg_bitbm25, present default with positions", "bitbm25", ", positions = true, pending_analyzed = off", _REUSE)  # --fair
EARLIER = Side("pg_search, partitioned, no parallel workers", "pg_search", settings=SIDES[3].settings)
WORKERS = "the image's workers"
# --fair: what ParadeDB's docs offer for writes, or for searches beside them, each an index option (without a
# recommended value: they name the trade-off); none of them with parallel workers but WORKERS
CANDIDATES = {
    "base": {},
    "partitioned": {"partition_by": "'ctid'", "target_segment_count": "8"},
    "one segment": {"target_segment_count": "1"},
    "smaller write buffer": {"mutable_segment_rows": "100"},
    "larger write buffer": {"mutable_segment_rows": "10000"},
    "larger merge layers": {"background_layer_sizes": "'100MB, 1GB'"},
    WORKERS: {WORKERS: "on"},
}
TUNE_MINUTES = 3  # a candidate's phases, at most
ROUNDS = 3  # fewer give no verdict
KEPT_UP = 0.95  # of the rows a second asked for
LEAST_GAP = 0.05  # between the medians: three rounds of equal sides agree by chance one time in four
NO_DIFFERENCE = "no measurable difference"
# the figures compared, 1 where more is better and -1 where less is
SEARCHES = {"reference_qps": 1, "reference_query_p50_ms": -1, "reference_query_p99_ms": -1, "query_qps": 1, "query_p50_ms": -1, "query_p99_ms": -1}
INSERTS = {"insert_p50_ms": -1, "insert_p99_ms": -1, "insert_max_ms": -1}
BULK = {"bulk_rows_per_s": 1, "bulk_stemmed_rows_per_s": 1}  # --defaults only
BULK_ROWS, BULK_LOADS = 100_000, 3


def _verdict(a: list, b: list, better: int) -> str:
    """`a` against `b`, a value a round each: faster or slower only if every round says so and
    the medians are LEAST_GAP of `b`'s apart."""
    n = min(len(a), len(b))
    if n < ROUNDS:
        return f"not judged: {n} of {ROUNDS} rounds"
    if None in (*a, *b):
        return "not measured"
    signs = {better * ((x > y) - (x < y)) for x, y in zip(a, b)}
    if abs(statistics.median(a) - statistics.median(b)) < LEAST_GAP * statistics.median(b):
        return NO_DIFFERENCE
    return "faster" if signs == {1} else "slower" if signs == {-1} else NO_DIFFERENCE


def _problems(rounds: list[dict]) -> list[str]:
    """What stops the comparison: failed statements, and counts that differ from the sequential
    scan's or from another side's (every side ends with the same rows)."""
    out, first = [], None
    for n, got in enumerate(rounds, 1):
        for name, g in got.items():
            at = f"round {n}, {name}"
            if "failed" in g:
                out.append(f"{at}: {g['failed']}")
                continue
            index, scan = g["counts"]["index"], g["counts"]["scan"]
            first = first or (at, scan)
            for what, want in (("a sequential scan", scan), (first[0], first[1])):
                bad = [k for k, (x, y) in enumerate(zip(index, want, strict=True)) if x != y]
                if bad:
                    out.append(f"{at}: {len(bad)} of {len(index)} counts differ from {what}'s; query text {bad[0]}: {index[bad[0]]}, not {want[bad[0]]}")
                    break
    return out


def compare(rounds: list[dict], against: tuple[Side, ...] = SIDES) -> dict:
    """The run's summary, by rules fixed before any result: every side's figures, one a round; and
    the headline, our better side against pg_search's, or what stops the comparison. A side below
    KEPT_UP in any round didn't keep up, and its searches aren't compared. An engine's better side
    is the one with more searches a second with writers (the rounds' median) of those that kept up;
    if none did, the one that wrote more rows a second. OUR_SIDES have no headline: every side is
    judged against the first, bulk loads too."""
    sides = {}
    bulk = BULK if against is OUR_SIDES else {}
    for side in against:
        all_runs = [got[side.name] for got in rounds if side.name in got]
        runs = [g for g in all_runs if "failed" not in g]
        row = {"engine": side.engine, "index_options": side.index_options, "settings": side.settings, "failed_statements": len(all_runs) - len(runs),
               "kept_up": all(g["insert_rows_per_s"] >= KEPT_UP * g["offered_rows_per_s"] for g in runs) if runs else None,
               **{k: [g[k] for g in runs] for k in (*SEARCHES, *INSERTS, *bulk, "insert_rows_per_s", "offered_rows_per_s", "index_bytes")}}
        row["searches with writers, against alone"] = (
            {k: _verdict(row[f"query_{k}{u}"], row[f"reference_{q}{k}{u}"], better) for k, q, u, better in
             (("qps", "", "", 1), ("p50", "query_", "_ms", -1), ("p99", "query_", "_ms", -1))}
            if row["kept_up"] else "not compared: " + ("the side didn't keep up with the rows asked for" if runs else "no finished round"))
        sides[side.name] = row
    problems = _problems(rounds)
    if problems:
        return {"sides": sides, "stopped": problems}

    if against is OUR_SIDES:
        base, *others = sides
        return {"sides": sides, "against": base, "verdicts": {n: {
            k: _verdict(sides[n][k], sides[base][k], better) if k not in SEARCHES or (sides[n]["kept_up"] and sides[base]["kept_up"])
            else "not compared: a side didn't keep up" for k, better in {**SEARCHES, **INSERTS, **bulk}.items()} for n in others}}

    def best(engine: str) -> str | None:
        ran = [n for n, row in sides.items() if row["engine"] == engine and row["query_qps"]]
        kept = [n for n in ran if sides[n]["kept_up"]]
        return max(kept or ran, key=lambda n: statistics.median(sides[n]["query_qps" if kept else "insert_rows_per_s"]), default=None)

    ours, theirs = best("bitbm25"), best("pg_search")
    if not ours or not theirs:
        return {"sides": sides, "headline": "not judged: an engine has not run yet"}
    behind = [n for n in (ours, theirs) if not sides[n]["kept_up"]]
    figures = {k: {"ours": sides[ours][k], "theirs": sides[theirs][k], "ours is": _verdict(sides[ours][k], sides[theirs][k], better)}
               for k, better in {**({} if behind else SEARCHES), **INSERTS}.items()}
    return {"sides": sides, "headline": {"ours": ours, "theirs": theirs, "searches": f"not compared: {', '.join(behind)} didn't keep up" if behind else "compared",
                                         "figures": figures}}


def _bulk(dsn: str, side: Side, table: str, seed: int) -> dict:
    """COPYs of BULK_ROWS rows, a transaction each, into `side`'s index, then into one with the
    default tokenizer and the English stemmer: rows a second (the median) and the WAL written."""
    from . import corpus

    out = {}
    first = 1 << 40  # above every id the writers used
    for key, ddl in (("bulk", None), ("bulk_stemmed", f"CREATE INDEX {table}_idx ON {table} USING bitbm25 (body) WITH (stemmer = 'en'{side.index_options})")):
        with _connect(dsn) as c:
            if ddl:
                c.execute(f"DROP INDEX {table}_idx")
                c.execute(ddl)
            took, wal = [], []
            for k in range(BULK_LOADS):
                docs = corpus.synthetic(BULK_ROWS, seed=seed * 1000 + 900 + k)
                c.execute("CHECKPOINT")
                at = c.execute("SELECT pg_current_wal_insert_lsn()").fetchone()[0]
                t = time.perf_counter()
                with c.cursor().copy(f"COPY {table} (id, body) FROM STDIN") as cp:
                    for i, d in enumerate(docs):
                        cp.write_row((first + i, d))
                took.append(time.perf_counter() - t)
                wal.append(int(c.execute("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), %s::pg_lsn)", [at]).fetchone()[0]))
                first += BULK_ROWS
        out |= {f"{key}_rows_per_s": BULK_ROWS / statistics.median(took), f"{key}_seconds": took, f"{key}_wal_bytes": wal}
    return out


def _side(c, side: Side, table: str, kw: dict, bulk: bool = False) -> dict:
    """One side's run on a fresh copy of the loaded table: its index and settings, then `measure`."""
    with _connect(c.dsn("bench")) as admin:
        admin.execute("DROP DATABASE IF EXISTS side WITH (FORCE)")
        admin.execute("CREATE DATABASE side TEMPLATE loaded")
        for name, value in side.settings.items():
            admin.execute(f"ALTER DATABASE side SET {name} = {_lit(value)}")
    with _connect(c.dsn("side")) as con:
        con.execute(f"CREATE EXTENSION IF NOT EXISTS {'pg_bitbm25' if side.engine == 'bitbm25' else 'pg_search'}")
        t = time.perf_counter()
        con.execute(side.index(table))
        built = time.perf_counter() - t
        _settle(con, table)
        con.execute("CHECKPOINT")
        held = {"extensions": dict(con.execute("SELECT extname, extversion FROM pg_extension").fetchall()),
                "server_settings": dict(con.execute("SELECT name, current_setting(name) FROM pg_settings WHERE source <> 'default'").fetchall())}
    reader = reader_sql(side.engine, table, queries(seed=kw["seed"]))
    got = measure(c.dsn("side"), side.engine, reader, table, built, **kw, index_options=side.index_options)
    if bulk:
        got = {**got, **_bulk(c.dsn("side"), side, table, kw["seed"])}
    return {**got, "reader": reader[0] or reader[1], "index": side.index(table), **held}


def _theirs(name: str, options: dict) -> Side:
    return Side(name, "pg_search", settings={} if WORKERS in options else EARLIER.settings,
                theirs=", ".join(f"{k}={v}" for k, v in options.items() if k != WORKERS))


def _tune(measured, out: dict, save) -> Side | None:
    """pg_search's best setup for this load, by searches a second with writers among the candidates
    that kept up: each of CANDIDATES once (`measured` runs a side), then together those at least
    LEAST_GAP over base, of two that set the same option the better. One that fails is left out;
    a wrong count, or no candidate left, ends the run (`out["summary"]["stopped"]`, None)."""
    runs: dict[str, dict] = {}
    tuning = out["tuning"] = {"runs": runs, "behind": []}
    qps: dict[str, float] = {}

    def one(name: str, options: dict) -> bool:
        try:
            got = runs[name] = measured(_theirs(name, options))
        except Exception as e:  # noqa: BLE001 - reported, and the candidate is left out
            traceback.print_exc()
            runs[name] = {"failed": repr(e)}
        else:
            problems = _problems([{name: got}])
            if problems:
                out["summary"] = {"stopped": [f"tuning, {p}" for p in problems]}
            elif got["insert_rows_per_s"] >= KEPT_UP * got["offered_rows_per_s"]:
                qps[name] = got["query_qps"]
            else:
                tuning["behind"].append(name)
        save()
        return "stopped" not in out["summary"]

    if not all(one(name, options) for name, options in CANDIDATES.items()):
        return None
    options, used = {}, []
    for name in sorted(qps, key=qps.get, reverse=True) if "base" in qps else []:
        if name != "base" and qps[name] >= (1 + LEAST_GAP) * qps["base"] and not options.keys() & CANDIDATES[name].keys():
            options |= CANDIDATES[name]
            used.append(name)
    if len(used) > 1:
        tuning["combined"] = used
        if not one("combined", options):
            return None
    if not qps:
        out["summary"] = {"stopped": ["tuning: no candidate kept up with the rows asked for"]}
        return None
    best = tuning["best"] = max(qps, key=qps.get)
    return _theirs(f"pg_search, tuned ({best})", options if best == "combined" else CANDIDATES[best])


def pg_search_docker(a, settings: list[str], run) -> dict:
    """SIDES (OUR_SIDES with `a.defaults`; with `a.fair`, after `_tune`, FRESH, the tuned pg_search and EARLIER) in one container of ParadeDB's image with ours built in (`a.commit`), `a.rounds` times,
    each round starting one side later. The first failure or unequal count ends the run. What there
    is goes to `a.out` after every side; the container is removed whatever happens."""
    from . import competitors

    table = "writes_docs"
    sides = OUR_SIDES if a.defaults else SIDES
    kw = {"minutes": a.minutes, "writers": a.writers, "rate": a.rate, "readers": a.readers, "rows": a.rows, "batch": a.batch, "churn": a.churn, "seed": a.seed} | ({"prepared": True} if a.fair else {})
    c = competitors.Container(competitors.ENGINES[PARADEDB], a.commit, run, settings=[*settings, "fsync=on", "synchronous_commit=on"])
    rounds: list[dict] = []
    out = {"mode": "--pg-search-docker", "image": c.image, "commit": a.commit, "server": " ".join(f"-c {x}" for x in c.settings),
           "index_state": INDEX_STATE, "rounds": rounds, "summary": {}}
    c.up()
    try:
        c.ready()
        with _connect(c.dsn("bench")) as admin:
            admin.execute("CREATE DATABASE loaded TEMPLATE template0")
        with _connect(c.dsn("loaded")) as con:
            _load(con, table, a.rows, a.seed)
            _settle(con, table)
        with _connect(c.dsn("bench")) as admin:  # nothing may be connected to a database that is copied
            admin.execute("ALTER DATABASE loaded ALLOW_CONNECTIONS false")
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'loaded'")
        if a.fair:
            def measured(side: Side) -> dict:
                print(f"tuning: {side.name}", file=sys.stderr, flush=True)
                return _side(c, side, table, kw | {"minutes": min(a.minutes, TUNE_MINUTES)})

            tuned = _tune(measured, out, lambda: _save(a.out, out))
            if tuned is None:
                _save(a.out, out)
                return out
            sides = (FRESH, tuned) if out["tuning"]["best"] == "partitioned" else (FRESH, tuned, EARLIER)
        for n in range(a.rounds):
            rounds.append({})
            at = n % len(sides)
            for side in sides[at:] + sides[:at]:
                print(f"round {n + 1} of {a.rounds}: {side.name}", file=sys.stderr, flush=True)
                try:
                    rounds[-1][side.name] = _side(c, side, table, kw, bulk=a.defaults)
                except Exception as e:  # noqa: BLE001 - reported, and it stops the run
                    traceback.print_exc()
                    rounds[-1][side.name] = {"failed": repr(e)}
                out["summary"] = compare(rounds, sides)
                _save(a.out, out)
                if "stopped" in out["summary"]:
                    return out
    finally:
        c.down()
    return out


def _docker(a, settings: list[str], lock, quiet) -> dict:
    """As `bench.wave`'s competitor flags: Docker and the image checked before the bench lock, the
    shared server, where the machine has one, stopped while the container runs."""
    from . import competitors, wave

    competitors.check([PARADEDB], a.commit, competitors.run_cmd)
    with wave._unwinding(), wave.bench_lock(False, lock or wave.LOCK, quiet or wave.QUIET, who="bench.writes --pg-search-docker"):
        try:
            shared = wave._running(wave.RELEASE, wave.SHARED_DATA)
        except FileNotFoundError:  # no such Postgres here
            shared = False
        if shared:
            wave._cmd("sh", wave.PG_SH, "stop")
        try:
            return pg_search_docker(a, settings, competitors.run_cmd)
        finally:
            if shared:
                wave._cmd("sh", wave.PG_SH, "start")


def parse_tuple(text: str) -> tuples.Tuple:
    """A tuple as `a,r,m,t`: on/off switches and the threshold in MB, e.g. `on,on,off,4`."""
    parts = [x.strip().lower() for x in text.split(",")]
    if len(parts) != 4 or any(x not in ("on", "off") for x in parts[:3]):
        raise SystemExit(f"--tuple {text!r}: a,r,m,t with a, r, m on or off and t in MB, e.g. on,on,off,4")
    return tuples.Tuple(parts[0] == "on", parts[1] == "on", parts[2] == "on", float(parts[3]))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", help="the server to run on: the write-path gates' equal-work run (not with --pg-search-docker)")
    ap.add_argument("--minutes", type=float, default=10, help="--pg-search-docker: each phase's minutes")
    ap.add_argument("--rounds", type=int, default=ROUNDS, help=f"--pg-search-docker: rounds of the four sides; fewer than {ROUNDS} give no verdict")
    ap.add_argument("--writers", type=int, default=8)
    ap.add_argument("--rate", type=int, default=200, help="each writer's rows a second")
    ap.add_argument("--readers", type=int, default=8, help="top-10 readers")
    ap.add_argument("--counts", type=int, default=0, help="count readers (equal-work run)")
    ap.add_argument("--aggs", type=int, default=0, help="aggregate readers (equal-work run)")
    ap.add_argument("--parallel-top10", type=int, default=0, help="parallel top-10 readers (equal-work run)")
    ap.add_argument("--rows", type=int, default=500_000)
    ap.add_argument("--work-rows", type=int, default=960_000, help="the rows the writers commit between them (equal-work run)")
    ap.add_argument("--max-seconds", type=int, default=900, help="the hard stop: reached first, the run is incomplete")
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--churn", type=float, default=0.1)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--index-options", default=None,
                    help="our index's WITH options, e.g. ', tokenizer = \'whitespace\''; 'none': optionless (the default as shipped)")
    ap.add_argument("--tuple", help="the tuple's settings, set explicitly: a,r,m,t (e.g. on,on,off,4)")
    ap.add_argument("--binary", default="w0", choices=sorted(tuples.OBSERVERS), help="the installed binary: what it can observe (tuples.OBSERVERS)")
    ap.add_argument("--build", default="release", choices=("release", "measure"))
    ap.add_argument("--partition-by", action="store_true", help="add a grp column and partition_by = 'grp'")
    ap.add_argument("--standby-dsn")
    ap.add_argument("--standby-readers", type=int, default=0)
    ap.add_argument("--server-log", help="the server's log file: autovacuum runs and the swap trace")
    ap.add_argument("--reference-seconds", type=float, default=60.0, help="G1's readers-alone reference")
    ap.add_argument("--smoke", action="store_true", help=f"the smoke run: {SMOKE}")
    ap.add_argument("--pg-search-docker", action="store_true",
                    help="compare with pg_search, four sides in one container of ParadeDB's image with ours built in (Docker started by the user; "
                         "BENCH_DOCKER=podman runs podman)")
    ap.add_argument("--defaults", action="store_true", help="--pg-search-docker: ours only, with each pending-list setting off and on, and bulk loads")
    ap.add_argument("--fair", action="store_true",
                    help="--pg-search-docker: tune pg_search for this load first, then its best setup against ours at its present default, all prepared")
    ap.add_argument("--commit", help="--pg-search-docker: our extension's commit (short), as the image's bitbm25.commit label carries it")
    ap.add_argument("--server-setting", action="append", default=[], metavar="NAME=VALUE",
                    help="--pg-search-docker: a setting of the container's server, for every side; without any, those the image picks for the "
                         "machine. fsync and synchronous_commit are always on")
    ap.add_argument("--out", help="also write the result's JSON here")
    ap.add_argument("--run-id", help="variant=goal|autovacuum|mixed_readers,repetition=<n>,build=<release digest>: the run's identity for the "
                                     "publication ceiling (tuples.CEILING_RUNS; seed and fsync come from the run)")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None, lock=None, quiet=None) -> int:
    a = parse_args(argv)
    for x in a.server_setting:
        name, eq, _ = x.partition("=")
        if not eq or not SETTING.fullmatch(name):
            raise SystemExit(f"--server-setting {x!r}: NAME=VALUE, e.g. shared_buffers=8GB")
    if a.pg_search_docker:
        if a.dsn:
            raise SystemExit("--dsn is the native run's: --pg-search-docker runs on a container of its own")
        if not a.commit:
            raise SystemExit("--pg-search-docker: --commit names our extension's commit, which the image's bitbm25.commit label must carry")
        if a.index_options is not None:
            raise SystemExit("--index-options is the native run's: --pg-search-docker's four sides are fixed (SIDES)")
        if a.fair and a.defaults:
            raise SystemExit("--fair and --defaults are two different comparisons: give one")
        out = _docker(a, a.server_setting, lock, quiet)
    else:
        if not a.dsn:
            raise SystemExit("--dsn (the server to run on) is required, or --pg-search-docker")
        if a.commit or a.server_setting or a.defaults or a.fair:
            raise SystemExit("--commit, --server-setting, --defaults and --fair are --pg-search-docker's")
        if a.run_id:
            ceiling_id(a.run_id, a.seed, False)  # refused before the run, not after it
        if a.smoke:
            a.rows, a.work_rows, a.writers, a.readers, a.max_seconds = (SMOKE[k] for k in ("rows", "work_rows", "writers", "readers", "max_seconds"))
            a.reference_seconds = min(a.reference_seconds, 10.0)
        opts = None if a.index_options == "none" else (a.index_options if a.index_options is not None else ", tokenizer = 'whitespace'")
        out = run(a.dsn, work_rows=a.work_rows, max_seconds=a.max_seconds, writers=a.writers, rate=a.rate,
                  mix=Mix(a.readers, a.counts, a.aggs, a.parallel_top10), rows=a.rows, batch=a.batch, churn=a.churn, seed=a.seed,
                  index_options=opts, tuple_=parse_tuple(a.tuple) if a.tuple else None, partition_by="grp" if a.partition_by else None,
                  standby_dsn=a.standby_dsn, standby_readers=a.standby_readers, server_log=a.server_log, build=a.build, binary=a.binary,
                  reference_seconds=a.reference_seconds)
        if a.run_id:
            out["run_id"] = ceiling_id(a.run_id, a.seed, out["fsync"])
    print(_save(a.out, out))
    return int("stopped" in out.get("summary", {}))


if __name__ == "__main__":
    sys.exit(main())
