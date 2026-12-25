"""Updates that change only a filter column: HOT updates, automatic rebuilds, and the standby (red team round 26, A3).

The critic wrote: "We filter on `status`, so it is in your index. Every status change is a non-HOT update, so a new
entry in your index. Your worker ran REINDEX CONCURRENTLY every few hours, and each time our read replicas rebuilt
the cache from the table." pg_calipers rebuilds a format 5 index once vacuum has removed as many rows since its build
as the build had, and every non-HOT update leaves one dead version for vacuum to remove.

Each argument is one variant, each from nothing:
- calipers_in: one calipers index on (embedding, tenant, status).
- calipers_out: one calipers index on (embedding, tenant); `status` is in no index.
- hnsw: a pgvector HNSW index on embedding (m 16, ef_construction 64) and a B-tree on (tenant, status).

A primary loads the first UPD_ROWS rows (200,000) of Cohere 1M as halfvec(768) into
docs(id int PRIMARY KEY, tenant int, status int, embedding halfvec(768)) (tenant = id % 1000, status = id % 5;
fillfactor UPD_FILL, 100 by default), builds the variant's indexes, and has a streaming hot standby (gaptest.py's
setup: hot_standby_feedback on, autovacuum on, calipers.reindex_growth 2) that has answered one query.

Then for UPD_SECONDS (600): UPD_CLIENTS (4) clients on the primary run, closed-loop,
  UPDATE docs SET status = (status + 1) % 5 WHERE id = <random>
one a transaction, while 100 clients query the standby, 100 queries a second, 500 ms statement_timeout (gaptest.py's
Load: SELECT id FROM docs ORDER BY embedding <=> $1::halfvec LIMIT 10). A sampler reads every 2 s: the table's
n_tup_upd and n_tup_hot_upd, its autovacuum count, the primary's WAL position, each node's pg_calipers directory size,
and (calipers) calipers_reindexes on the primary and calipers_table_reads on the standby. After the run: updates a second,
the HOT share, autovacuum runs, the automatic REINDEXes the primary's log names (and their seconds), WAL bytes a
update, the largest pg_calipers directory on each node, the standby's seconds with an index listed by
calipers_table_reads, its bad seconds (a timeout or a p99 over 50 ms) and p50/p99, and the index's size at the end.

Servers: as gaptest.py (VECBENCH_PG, OS user vecbench, 127.0.0.1 ports 28950-28951, data under /root/vecbench/gap,
stopped and removed at the end). Knobs: UPD_ROWS, UPD_SECONDS, UPD_CLIENTS, UPD_FILL; UPD_RATE (updates a second in all,
paced across the clients; 0, the default, runs them closed-loop) and UPD_RECALL (calipers.recall for the standby's queries,
set on the database; HNSW keeps ef_search 40).

Usage, as root: .venv/bin/python -I lab/vec/updates.py calipers_in calipers_out hnsw
"""
import os, random, re, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np
import psycopg

from common import Dataset
import gaptest as g
import multinode as mn
import ops

ROWS = int(os.environ.get("UPD_ROWS", "200000"))
SECONDS = float(os.environ.get("UPD_SECONDS", "600"))
CLIENTS = int(os.environ.get("UPD_CLIENTS", "4"))
FILL = int(os.environ.get("UPD_FILL", "100"))
RATE = float(os.environ.get("UPD_RATE", "0"))  # updates a second in all, paced (0: closed loop)
RECALL = os.environ.get("UPD_RECALL", "")  # calipers.recall for the standby's queries ('' leaves exact search)
VARIANTS = ("calipers_in", "calipers_out", "hnsw")
P, S = g.P, g.S
T = "docs"
g.SQL = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
REBUILT = re.compile(r"rebuilt it with REINDEX CONCURRENTLY in ([\d.]+) s")


def setup(variant, ds):
    g.pg("initdb", "-D", P[0], "-U", "bench", "--no-sync", "--data-checksums")
    with open(P[0] / "postgresql.conf", "a") as fh:
        fh.write(g.conf(P[1], "default"))
    g.start(P)
    with mn.connect(g.ci(P)) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
        c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding halfvec({ds.d}), tenant int, status int) WITH (fillfactor = {FILL})")
        ops.copy_rows(c, np.arange(ROWS, dtype=np.int32), np.asarray(ds.base[:ROWS]), table=T, half=True)
        c.execute(f"UPDATE {T} SET tenant = id % 1000, status = id % 5")
        c.execute(f"VACUUM FULL {T}")
        t0 = time.time()
        if variant == "calipers_in":
            c.execute(f"CREATE INDEX docs_ix ON {T} USING calipers (embedding halfvec_cosine_ops, tenant, status)")
        elif variant == "calipers_out":
            c.execute(f"CREATE INDEX docs_ix ON {T} USING calipers (embedding halfvec_cosine_ops, tenant)")
        else:
            c.execute(f"CREATE INDEX docs_ix ON {T} USING hnsw (embedding halfvec_cosine_ops)")
            c.execute(f"CREATE INDEX docs_ts ON {T} (tenant, status)")
        build_s = time.time() - t0
        if RECALL and variant != "hnsw":
            c.execute(f"ALTER DATABASE postgres SET calipers.recall = {float(RECALL)}")  # (in the catalog: the standby has it)
        c.execute(f"VACUUM ANALYZE {T}")
        c.execute("CHECKPOINT")
    g.pg("pg_basebackup", "-h", "127.0.0.1", "-p", P[1], "-U", "bench", "-D", S[0], "-X", "stream", "-c", "fast",
         "-R", "-C", "-S", "gap_standby")
    mn.auto_conf(S, f"port = {S[1]}\n")
    g.start(S)
    with mn.connect(g.ci(P)) as c:
        lsn = ops.lsn_int(c.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0])
    if mn.wait_replay(g.ci(S), lsn) is None:
        sys.exit("the standby did not replay the primary's WAL within 600 s")
    with mn.connect(g.ci(S)) as c:
        c.execute(g.SQL, (LITS[0],)).fetchall()
    g.say(f"[{variant}] {ROWS} rows, fillfactor {FILL}, indexes built in {build_s:.1f} s; standby streaming; "
          f"updates {'%g a second' % RATE if RATE else 'closed loop'}; standby queries {'calipers.recall ' + RECALL if RECALL and variant != 'hnsw' else 'as set'}")


def updater(stop_at, counts, i):
    rnd = random.Random(1000 + i)
    gap = CLIENTS / RATE if RATE else 0.0
    with psycopg.connect(g.ci(P), autocommit=True, prepare_threshold=0) as c:
        start = time.time()
        while time.time() < stop_at:
            if gap:
                time.sleep(max(0.0, start + counts[i] * gap - time.time()))
            c.execute(f"UPDATE {T} SET status = (status + 1) %% 5 WHERE id = %s", (rnd.randrange(ROWS),))
            counts[i] += 1


def sampler(variant, stop_at, out):
    pc, sc = mn.connect(g.ci(P)), mn.connect(g.ci(S))
    try:
        while time.time() < stop_at + 30:
            now = time.time()
            upd, hot, av = pc.execute(f"SELECT n_tup_upd, n_tup_hot_upd, autovacuum_count FROM pg_stat_user_tables WHERE relname = '{T}'").fetchone()
            lsn = ops.lsn_int(pc.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0])
            rq = tr = None
            if variant.startswith("calipers"):
                try:
                    rq = [tuple(r) for r in pc.execute("SELECT * FROM calipers_reindexes").fetchall()]
                    tr = sc.execute("SELECT count(*) FROM calipers_table_reads").fetchone()[0]
                except psycopg.Error:
                    pass
            out.append((now, upd, hot, av, lsn, ops.du(P[0] / "pg_calipers"), ops.du(S[0] / "pg_calipers"), rq, tr))
            time.sleep(max(0.0, 2.0 - (time.time() - now)))
    finally:
        pc.close()
        sc.close()


def run(variant, ds):
    g.clean()
    g.DIR.mkdir(parents=True)  # (as gaptest.py's main: the servers' OS user cannot make it under /root)
    ops.own(g.DIR)
    setup(variant, ds)
    since = len(g.log_text(P))
    t0 = time.time() + 2
    stop_at = t0 + SECONDS
    load = g.Load(g.ci(S), LITS, t0, stop_at)
    load.start()
    counts = [0] * CLIENTS
    samples = []
    th = [threading.Thread(target=updater, args=(stop_at, counts, i), daemon=True) for i in range(CLIENTS)]
    sm = threading.Thread(target=sampler, args=(variant, stop_at, samples), daemon=True)
    time.sleep(max(0.0, t0 - time.time()))
    for x in th + [sm]:
        x.start()
    for x in th:
        x.join()
    load.finish()
    sm.join(timeout=60)
    text = g.log_text(P)[since:]
    rebuilds = [float(m.group(1)) for m in REBUILT.finditer(text)]
    issues = g.issues(text)
    rows = [r for r in load.rows if r[0] >= t0]
    n, p50, p99, tos = g.window(rows)
    bad = sum(1 for sec in g.per_second(rows, t0).values() if any(k == "timeout" for _, k in sec)
              or np.percentile([l for l, k in sec if k == "ok"] or [0], 99) > 0.05)
    first, last = samples[0], samples[-1]
    upd = last[1] - first[1]
    hot = last[2] - first[2]
    wal = last[4] - first[4]
    reads_s = 2 * sum(1 for s in samples if s[8])
    with mn.connect(g.ci(P)) as c:
        size = c.execute("SELECT pg_size_pretty(sum(pg_relation_size(indexrelid))) FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchone()[0]
    g.say(f"[{variant}] {sum(counts)} updates in {SECONDS:.0f} s ({sum(counts) / SECONDS:.0f}/s); HOT {hot} of {upd} "
          f"({100 * hot / max(upd, 1):.0f}%); autovacuums {last[3] - first[3]}; automatic REINDEXes {len(rebuilds)} "
          f"({', '.join(f'{x:.0f} s' for x in rebuilds) or '-'}); WAL {wal / max(upd, 1):.0f} bytes an update; "
          f"pg_calipers at most {max(s[5] for s in samples)} MB primary, {max(s[6] for s in samples)} MB standby; "
          f"standby: {reads_s} s with an index reading the table, {bad} bad seconds, {n} queries p50 {p50} p99 {p99} ms, "
          f"{tos} timeouts, errors {dict(list(load.errors.items())[:3])}; index size at the end {size}; issues {issues[:3]}")
    g.clean()


if __name__ == "__main__":
    want = [a for a in sys.argv[1:] if a in VARIANTS]
    if not want or len(want) != len(sys.argv[1:]):
        sys.exit(f"usage: updates.py {' | '.join(VARIANTS)} ...")
    ds = Dataset("cohere-1m")
    LITS = ["[" + ",".join(f"{x:.6f}" for x in q) + "]" for q in ds.queries[:200]]
    try:
        for v in want:
            run(v, ds)
    finally:
        g.clean()
