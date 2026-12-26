"""Read checks in Postgres: what it costs a search to check each cache unit it reads (pg_calipers).

Two calipers indexes on one table, built by the same build with the same options but one:
  <table>_calipers_rc0  WITH (read_checks = false): a CALIPR08 cache, no checks
  <table>_calipers_rc1  the default: a CALIPR10 cache (CALIPR09 without the basis's int16 copy), every unit checked as it is read

Each round runs both indexes, in the order A B B A in odd rounds and B A A B in even ones, so
that drift in the machine falls on both alike. For each index and setting: the query set once
untimed, then three timed passes in one connection (the other index dropped in a transaction
that is rolled back, as pgbench.py does); the row logged is the middle pass. With --clients C,
the same settings then run from C connections at once (the other index marked invalid for the
run, as pgbench.py does: a throwaway benchmark database only). Recall is against exact truth.

  python -I lab/vec/readcost.py cohere-1m [--rounds 3] [--nq 200] [--clients 8] [--pair rc0,rc1]

--pair names the two indexes by their suffix: rc0 and rc1 are built if they are missing; `calipers`
is pgbench.py's own index, <table>_calipers, which must exist. A pair of two caches in different
layouts (a REINDEX by a newer build writes the newer layout; an index it has not rebuilt keeps
the older one) measures what the layout costs. While an index runs, every other index on the
table that is not a b-tree is dropped in a transaction that is rolled back.

Both indexes stay after the run (about 0.6 GB of cache each on Cohere 1M); drop them by hand.
"""
import argparse, sys, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import pgbench
from common import Dataset, log, recall

SETTINGS = [("recall=0.95", ["SET calipers.probes = 0", "SET calipers.recall = 0.95"]),
            ("probes=64", ["SET calipers.probes = 64"]),
            ("probes=256", ["SET calipers.probes = 256"]),
            ("exact", ["SET calipers.probes = 0", "SET calipers.recall = 1"])]
KINDS = {"rc0": "WITH (read_checks = false)", "rc1": ""}


def build(c, ds, kind):
    """The index `kind` with pgbench.py's calipers options, if it is missing; logs its build."""
    name = f"{pgbench.table(ds)}_calipers_{kind}"
    if c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (name,)).fetchone():
        return name
    c.execute("CREATE EXTENSION IF NOT EXISTS pg_calipers CASCADE")
    c.execute("SET maintenance_work_mem = '6GB'")
    c.execute("SET max_parallel_maintenance_workers = 7")
    c.execute(f"ALTER TABLE {pgbench.table(ds)} SET (parallel_workers = 7)")
    cols = ", ".join(pgbench.col(n) for n in pgbench.CALIPERS_COLS)
    start = time.perf_counter()
    c.execute(f"CREATE INDEX {name} ON {pgbench.table(ds)} USING calipers (embedding vector_cosine_ops, {cols}) {KINDS[kind]}")
    seconds = time.perf_counter() - start
    files = c.execute("SELECT pg_relation_size(%s::regclass)", (name,)).fetchone()[0]
    log("readcost_build", ds.name, index=kind, seconds=f"{seconds:.1f}", index_mb=files >> 20)
    return name


def magic(c, name):
    """The first 8 bytes of the index's cache file, which name its layout (CALIPR08: no read checks; CALIPR09 and
    CALIPR10: read checks; before 0.6.0, PROVEN06 to PROVEN10, as in the journal); read from the data directory, so this runs on the server's machine."""
    data = c.execute("SELECT current_setting('data_directory')").fetchone()[0]
    db, oid = c.execute("SELECT (SELECT oid FROM pg_database WHERE datname = current_database()), %s::regclass::oid", (name,)).fetchone()
    files = sorted(Path(data if isinstance(data, str) else data.decode(), "pg_calipers", str(db)).glob(f"{oid}-*"))
    if not files:
        return "none"
    with open(files[-1], "rb") as f:
        return f.read(8).decode(errors="replace")


def others(c, ds, own):
    """The table's indexes other than `own` that are not b-trees: those a search could be planned on."""
    names = c.execute(
        "SELECT i.indexrelid::regclass::text FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
        "JOIN pg_am a ON a.oid = x.relam WHERE i.indrelid = %s::regclass AND a.amname <> 'btree' AND x.relname <> %s",
        (pgbench.table(ds), own)).fetchall()
    # The benchmark database is SQL_ASCII, so names arrive as bytes (as in pgbench.indexes).
    return [r[0].decode() if isinstance(r[0], (bytes, bytearray, memoryview)) else r[0] for r in names]


def one_client(c, ds, own, Q, gt, rnd):
    sql = f"SELECT id FROM {pgbench.table(ds)} ORDER BY embedding <=> %s LIMIT 10"
    with c.transaction(force_rollback=True):
        for other in others(c, ds, own):
            c.execute(f"DROP INDEX {other}")
        c.execute(f"SELECT calipers_prewarm('{own}'::regclass)")
        c.execute("SET LOCAL enable_seqscan = off")
        for label, settings in SETTINGS:
            with c.transaction(force_rollback=True):
                for s in settings:
                    c.execute(s.replace("SET ", "SET LOCAL ", 1))
                pgbench.planned(c, sql, Q[0], own)
                cur = c.cursor(binary=True)
                passes = []
                for timed in (False, True, True, True):
                    ids, ms = [], np.empty(len(Q))
                    for i, q in enumerate(Q):
                        t = time.perf_counter()
                        rows = cur.execute(sql, (q,), prepare=True).fetchall()
                        ms[i] = (time.perf_counter() - t) * 1e3
                        ids.append([r[0] for r in rows])
                    if timed:
                        passes.append(ms)
                passes.sort(key=np.median)
                ms = passes[1]
                log("readcost_run", ds.name, index=own.rsplit("_", 1)[1], round=rnd, setting=label, recall=f"{recall(ids, gt[:len(Q)], 10):.4f}",
                    ms_median=f"{np.median(ms):.3f}", ms_mean=f"{ms.mean():.3f}", ms_p95=f"{np.quantile(ms, .95):.3f}",
                    pass_medians="/".join(f"{np.median(p):.3f}" for p in passes), nq=len(Q))


def many_clients(c, ds, own, Q, clients, rnd):
    sql = f"SELECT id FROM {pgbench.table(ds)} ORDER BY embedding <=> %s LIMIT 10"
    for label, settings in SETTINGS:
        qps = pgbench.throughput(c, ds, own, sql, settings, Q, clients)
        log("readcost_clients", ds.name, index=own.rsplit("_", 1)[1], round=rnd, setting=label, clients=clients, qps=f"{qps:.0f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--nq", type=int, default=200)
    ap.add_argument("--clients", type=int, default=0)
    ap.add_argument("--pair", default="rc0,rc1")
    a = ap.parse_args()
    pair = a.pair.split(",")
    assert len(pair) == 2 and all(k in KINDS or k == "calipers" for k in pair), a.pair
    ds = Dataset(a.dataset)
    if ds.meta.get("metric", "cos") != "cos":
        sys.exit("readcost.py runs the cosine datasets")
    Q, gt = ds.queries[:a.nq], ds.gt
    with psycopg.connect(pgbench.DSN, autocommit=True) as c:
        register_vector(c)
        names = {k: f"{pgbench.table(ds)}_calipers" if k == "calipers" else build(c, ds, k) for k in pair}
        for k, name in names.items():
            c.execute(f"SELECT calipers_prewarm('{name}'::regclass)")  # (the cache file is made if it is missing)
            log("readcost_cache", ds.name, index=k, magic=magic(c, name))
        for rnd in range(1, a.rounds + 1):
            a_, b_ = pair
            order = [a_, b_, b_, a_] if rnd % 2 else [b_, a_, a_, b_]
            for k in order:
                one_client(c, ds, names[k], Q, gt, rnd)
            if a.clients > 1:
                for k in order[:2]:
                    many_clients(c, ds, names[k], Q, a.clients, rnd)


if __name__ == "__main__":
    main()
