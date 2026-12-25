"""Cohere 1M split over four Postgres nodes, as a sharded deployment would hold it: does each engine
still give its recall and speed when every query goes to all shards and the answers are merged?

Four shard clusters (ports 28941-28944) each hold the rows with id % 4 = s, vectors stored inline,
and one engine's index at a time: calipers, or pgvector HNSW (m 16, ef_construction 200). A run
builds the index it needs and drops the other. Two ways to query them:

  scatter    the client sends the query to the four shards at once (one connection each, in
             threads) and merges their top 10 by distance: what Citus's coordinator, or an
             application that shards by itself, does.
  fdw        a coordinator (port 28940) with postgres_fdw: a table partitioned by id % 4 whose
             partitions are the shards' tables. Checked for exactness (calipers's default search is
             exact, so the merged answer must equal the exact global top 10) and timed, both as a
             plain query on the partitioned table and through nearest(q, k), which sends the
             LIMIT to every shard (see NEAREST), and through nearest_par(q, k), which sends the
             query to the four shards at once with dblink's asynchronous calls (see NEAREST_PAR).
             nearest_seq(q, k) is its control: the same dblink calls, each shard's answer read
             before the next shard is asked (nearest() ships each shard's 10 vectors as text and
             the coordinator computes the distances; the dblink pair ship ids and distances, so
             only nearest_seq against nearest_par measures what running the shards at once gives).

Latency is the median over the queries, after one untimed pass; throughput runs C client threads,
each doing scatter-gather. Recall is against the global exact top 10 (data/vec/cohere-1m/gt.i32).
All the nodes share this machine's cores, so the numbers compare engines in the same layout; they
do not show what four machines would give.

Usage: python -I lab/vec/shards.py setup | run [--nq 300] | fdw | stop
"""
import argparse, concurrent.futures as cf, os, shutil, subprocess, sys, threading, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log, recall

BIN = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-bench")).expanduser().resolve() / "18.7" / "bin"
DIR = Path(os.environ.get("SHARDS_DIR", "~/vecbench/shards")).expanduser().resolve()
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
SHARDS = [(DIR / f"shard{s}", 28941 + s) for s in range(4)]
COORD = (DIR / "coord", 28940)
DS = "cohere-1m"
# In /dev/shm the files are memory already, and shared_buffers would hold the same pages again: four 1 GB pools on
# top of four 1 GB tables passed the 16 GB memory limit with the indexes and WAL. There each shard gets 256 MB.
SHARD_BUFFERS = "256MB" if str(DIR).startswith("/dev/shm") else "1GB"
# settings swept, per engine: (label, SET statements on each shard)
SETTINGS = {
    "calipers": [(f"probes={p}", [f"SET calipers.probes = {p}"]) for p in (16, 32, 64, 128, 256)] + [("exact", ["SET calipers.probes = 0"])],
    "hnsw": [(f"ef_search={e}", [f"SET hnsw.ef_search = {e}"]) for e in (20, 40, 80, 160, 320)],
}


def pg(*args, check=True):
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def connect(node, autocommit=True):
    c = psycopg.connect(f"host=localhost port={node[1]} user=bench dbname=postgres", autocommit=autocommit)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:
        pass
    return c


def start(node):
    if pg("pg_ctl", "-D", node[0], "status", check=False).returncode:
        pg("pg_ctl", "-D", node[0], "-l", node[0] / "server.log", "-w", "start")


def stop_all():
    for node in SHARDS + [COORD]:
        if node[0].exists():
            pg("pg_ctl", "-D", node[0], "-m", "fast", "-w", "stop", check=False)


def initdb(node, buffers):
    pg("initdb", "-D", node[0], "-U", "bench", "--no-sync", "-E", "UTF8", "--locale=C")
    with open(node[0] / "postgresql.conf", "a") as f:  # (no replicas: minimal WAL, at most 256 MB of it)
        f.write(f"listen_addresses = 'localhost'\nport = {node[1]}\nshared_buffers = {buffers}\nmaintenance_work_mem = 1GB\n"
                "max_parallel_maintenance_workers = 3\nfsync = off\nsynchronous_commit = off\njit = off\nmax_connections = 60\n"
                "wal_level = minimal\nmax_wal_senders = 0\nmax_wal_size = 256MB\n")
    start(node)


def copy_rows(c, ids, vecs):
    with c.cursor().copy("COPY items (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
        d = vecs.shape[1]
        copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f4", d)])
        for s in range(0, len(ids), 20_000):
            x = vecs[s : s + 20_000]
            buf = np.empty(len(x), dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, ids[s : s + len(x)], 4 + 4 * d, d, 0, x
            copy.write(buf.tobytes())
        copy.write(b"\xff\xff")


def setup(ds):
    stop_all()
    shutil.rmtree(DIR, ignore_errors=True)
    DIR.mkdir(parents=True)
    if AS:
        shutil.chown(DIR, "vecbench")
    for s, node in enumerate(SHARDS):
        initdb(node, SHARD_BUFFERS)
        with connect(node) as c:
            c.execute("CREATE EXTENSION vector")
            c.execute("CREATE EXTENSION pg_calipers")
        with connect(node) as c:
            c.execute(f"CREATE TABLE items (id int PRIMARY KEY, embedding vector({ds.d}))")
            c.execute("ALTER TABLE items ALTER COLUMN embedding SET STORAGE PLAIN")
            ids = np.arange(s, ds.n, 4, dtype=np.int32)
            copy_rows(c, ids, np.asarray(ds.base[s::4]))
            c.execute("ALTER TABLE items SET (parallel_workers = 3)")
            c.execute("VACUUM ANALYZE items")
    initdb(COORD, "256MB")
    with connect(COORD) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION postgres_fdw")
        c.execute("CREATE EXTENSION dblink")
        c.execute(f"CREATE TABLE items (id int, embedding vector({ds.d})) PARTITION BY LIST ((id % 4))")
        for s, node in enumerate(SHARDS):
            c.execute(f"CREATE SERVER shard{s} FOREIGN DATA WRAPPER postgres_fdw OPTIONS (host 'localhost', port '{node[1]}', dbname 'postgres', "
                      "extensions 'vector', async_capable 'true', fetch_size '100')")
            c.execute(f"CREATE USER MAPPING FOR bench SERVER shard{s} OPTIONS (user 'bench')")
            c.execute(f"CREATE FOREIGN TABLE items_{s} PARTITION OF items FOR VALUES IN ({s}) SERVER shard{s} OPTIONS (table_name 'items')")


USING = {"calipers": "calipers (embedding vector_cosine_ops)", "hnsw": "hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 200)"}


def use(engine):
    """Each shard with this engine's index only (built if missing, one shard at a time: with the shards in /dev/shm,
    four builds at once went past the 16 GB memory limit, and the kernel killed two shard servers)."""
    def one(s, node):
        with connect(node) as c:
            for other in USING:
                if other != engine:
                    c.execute(f"DROP INDEX IF EXISTS items_{other}")
            if not c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (f"items_{engine}",)).fetchone():
                t0 = time.time()
                c.execute("SET max_parallel_maintenance_workers = 0")  # (as when the four built at once: one core a build)
                c.execute(f"CREATE INDEX items_{engine} ON items USING {USING[engine]}")
                size = c.execute(f"SELECT pg_relation_size('items_{engine}')").fetchone()[0]
                log("shard_build", DS, shard=s, engine=engine, seconds=f"{time.time() - t0:.1f}", index_mb=size >> 20)
    for s, node in enumerate(SHARDS):
        one(s, node)


class Shards:
    """One connection per shard, for one client thread."""

    def __init__(self, engine, settings):
        self.cs = [connect(n) for n in SHARDS]
        for c in self.cs:
            for st in settings:
                c.execute(st)
        self.pool = cf.ThreadPoolExecutor(len(self.cs))

    def one(self, c, q):
        return c.execute("SELECT id, embedding <=> %s FROM items ORDER BY embedding <=> %s LIMIT 10", (q, q), prepare=True).fetchall()

    def query(self, q):
        rows = [r for f in [self.pool.submit(self.one, c, q) for c in self.cs] for r in f.result()]
        rows.sort(key=lambda r: (r[1], r[0]))
        return [r[0] for r in rows[:10]]

    def close(self):
        for c in self.cs:
            c.close()
        self.pool.shutdown()


def run(ds, nq, clients):
    for node in SHARDS:
        start(node)
    qs = ds.queries[:nq]
    for engine, sweep in SETTINGS.items():
        use(engine)
        for label, settings in sweep:
            sh = Shards(engine, settings)
            for q in qs:  # untimed pass: the pages in memory
                sh.query(q)
            ms, found = [], []
            for q in qs:
                t = time.perf_counter()
                found.append(sh.query(q))
                ms.append((time.perf_counter() - t) * 1e3)
            sh.close()
            # throughput: C client threads, each with its own four connections, for 10 s
            done, stop = [0] * clients, time.time() + 10
            def worker(i):
                w = Shards(engine, settings)
                j = i
                while time.time() < stop:
                    w.query(qs[j % nq])
                    j += clients
                    done[i] += 1
                w.close()
            ts = [threading.Thread(target=worker, args=(i,)) for i in range(clients)]
            t0 = time.time()
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            log("shard_run", DS, engine=engine, setting=label, shards=4, recall=f"{recall(found, ds.gt[:nq]):.4f}",
                ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.percentile(ms, 95):.3f}", clients=clients,
                qps=f"{sum(done) / (time.time() - t0):.0f}", nq=nq)


# postgres_fdw sends ORDER BY ... LIMIT to a foreign table that is queried alone, but not below the
# Merge Append of a partitioned table: each shard then streams its rows in order, 100 at a time,
# until the coordinator has its 10. This function queries each partition alone, so each shard gets
# the LIMIT and returns k rows. The shards are still queried one after another: async_capable is set, but
# the Limit node above each foreign scan rules out an async Append (the plan shows no Async Foreign Scan;
# the log's async_append field). It is inlined by the planner.
NEAREST = """CREATE OR REPLACE FUNCTION nearest(q vector, k int) RETURNS TABLE (id int, distance float8)
LANGUAGE sql STABLE PARALLEL SAFE AS $$
  SELECT id, distance FROM (
    {branches}
  ) s ORDER BY distance, id LIMIT k
$$"""


# postgres_fdw runs the four branches of nearest() one after another. This function sends the query to
# the four shards at once, each on a dblink connection kept for the session (with a prepared statement,
# so the vector's text crosses once), then reads the four results. Each dblink_get_result call waits for
# its own shard only; the empty result after each is read to free the connection for the next call.
NEAREST_PAR = """CREATE OR REPLACE FUNCTION nearest_par(q vector, k int) RETURNS TABLE (id int, distance float8)
LANGUAGE plpgsql AS $f$
#variable_conflict use_column
DECLARE
  s int;
  conns text[] := coalesce(dblink_get_connections(), '{{}}');
BEGIN
  FOR s IN 0..{last} LOOP
    IF NOT ('s' || s) = ANY (conns) THEN
      PERFORM dblink_connect('s' || s, format('host=localhost port=%s user=bench dbname=postgres', {port0} + s));
      PERFORM dblink_exec('s' || s, 'PREPARE nn(vector, int) AS SELECT id, embedding <=> $1 FROM items ORDER BY embedding <=> $1 LIMIT $2');
    END IF;
    PERFORM dblink_send_query('s' || s, format('EXECUTE nn(%L, %s)', q, k));
  END LOOP;
  RETURN QUERY SELECT r.id, r.d FROM (
    {gets}
  ) r ORDER BY r.d, r.id LIMIT k;
  FOR s IN 0..{last} LOOP
    PERFORM * FROM dblink_get_result('s' || s) AS t(id int, d float8);
  END LOOP;
END $f$"""


# The control for nearest_par: the same connections, prepared statement and merge, but each shard's answer is read
# (dblink(), which waits) before the next shard is asked.
NEAREST_SEQ = """CREATE OR REPLACE FUNCTION nearest_seq(q vector, k int) RETURNS TABLE (id int, distance float8)
LANGUAGE plpgsql AS $f$
#variable_conflict use_column
DECLARE
  s int;
  conns text[] := coalesce(dblink_get_connections(), '{{}}');
  got_ids int[] := '{{}}';
  got_d float8[] := '{{}}';
BEGIN
  FOR s IN 0..{last} LOOP
    IF NOT ('s' || s) = ANY (conns) THEN
      PERFORM dblink_connect('s' || s, format('host=localhost port=%s user=bench dbname=postgres', {port0} + s));
      PERFORM dblink_exec('s' || s, 'PREPARE nn(vector, int) AS SELECT id, embedding <=> $1 FROM items ORDER BY embedding <=> $1 LIMIT $2');
    END IF;
    SELECT got_ids || coalesce(array_agg(t.id), '{{}}'), got_d || coalesce(array_agg(t.d), '{{}}') INTO got_ids, got_d
      FROM dblink('s' || s, format('EXECUTE nn(%L, %s)', q, k)) AS t(id int, d float8);
  END LOOP;
  RETURN QUERY SELECT u.id, u.d FROM unnest(got_ids, got_d) AS u(id, d) ORDER BY u.d, u.id LIMIT k;
END $f$"""


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (a cluster made SQL_ASCII hands text out as bytes)


def shard_plan(q):
    """The plan shard 0 runs for the dblink functions' prepared statement, as Postgres plans it and forced generic:
    each must read the calipers index."""
    lit = "'[" + ",".join(f"{float(x):.9g}" for x in q) + "]'"
    with connect(SHARDS[0]) as c:
        for cache in ("auto", "force_generic_plan"):
            c.execute(f"SET plan_cache_mode = {cache}")
            c.execute(f"PREPARE nn_{cache}(vector, int) AS SELECT id, embedding <=> $1 FROM items ORDER BY embedding <=> $1 LIMIT $2")
            for _ in range(6):
                c.execute(f"EXECUTE nn_{cache}({lit}, 10)").fetchall()
            plan = "\n".join(text(r[0]) for r in c.execute(f"EXPLAIN EXECUTE nn_{cache}({lit}, 10)").fetchall())
            if "items_calipers" not in plan:
                sys.exit(f"shard 0 does not read items_calipers for the dblink statement ({cache}):\n{plan}")


def fdw(ds, nq=100):
    """Through the coordinator, calipers at its default (exact) setting: the merged answer must equal
    the global exact top 10. Both ways: the plain query on the partitioned table, and nearest()."""
    for node in SHARDS + [COORD]:
        start(node)
    use("calipers")
    with connect(COORD) as c:
        branches = "\n    UNION ALL ".join(f"(SELECT id, embedding <=> q AS distance FROM items_{s} ORDER BY embedding <=> q LIMIT k)" for s in range(len(SHARDS)))
        c.execute(NEAREST.format(branches=branches))
        gets = "\n    UNION ALL ".join(f"SELECT * FROM dblink_get_result('s{s}') AS t(id int, d float8)" for s in range(len(SHARDS)))
        c.execute(NEAREST_PAR.format(last=len(SHARDS) - 1, port0=SHARDS[0][1], gets=gets))
        c.execute(NEAREST_SEQ.format(last=len(SHARDS) - 1, port0=SHARDS[0][1]))
        q = ds.queries[0]
        shard_plan(q)
        ways = {"partitioned_table": "SELECT id FROM items ORDER BY embedding <=> %s LIMIT 10",
                "nearest_function": "SELECT id FROM nearest(%s, 10)",
                "nearest_seq_dblink": "SELECT id FROM nearest_seq(%s, 10)",
                "nearest_par_dblink": "SELECT id FROM nearest_par(%s, 10)"}
        for way, sql in ways.items():
            plan = "\n".join(text(r[0]) for r in c.execute("EXPLAIN (VERBOSE) " + sql, (q,)).fetchall()) if "dblink" not in way else ""
            print(plan)
            remote = [l for l in plan.splitlines() if "Remote SQL" in l]
            bad, ms = 0, []
            for timed in (False, True):
                for i in range(nq):
                    t = time.perf_counter()
                    got = [r[0] for r in c.execute(sql, (ds.queries[i],)).fetchall()]
                    ms.append((time.perf_counter() - t) * 1e3)
                    if timed:
                        # ties aside, the exact answer: compare the distances at each rank
                        d_got = np.sort(2 - 2 * (np.asarray(ds.base[sorted(got)]) @ ds.queries[i]))
                        bad += not np.allclose(d_got, ds.gt_d[i][:10], atol=1e-5)
                if not timed:
                    ms = []
            log("shard_fdw", DS, way=way, shards=4, queries=nq, mismatched=bad, ms_median=f"{np.median(ms):.2f}", ms_p95=f"{np.percentile(ms, 95):.2f}",
                order_by_pushed_down=bool(remote) and all("ORDER BY" in l for l in remote),
                limit_pushed_down=bool(remote) and all("LIMIT" in l for l in remote), async_append="Async Foreign Scan" in plan)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["setup", "run", "fdw", "stop"])
    ap.add_argument("--nq", type=int, default=300)
    ap.add_argument("--clients", type=int, default=4)
    a = ap.parse_args()
    ds = Dataset(DS)
    try:
        {"setup": lambda: setup(ds), "run": lambda: run(ds, a.nq, a.clients), "fdw": lambda: fdw(ds), "stop": lambda: None}[a.what]()
    finally:
        stop_all()


if __name__ == "__main__":
    main()
