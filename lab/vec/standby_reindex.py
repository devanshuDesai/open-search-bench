"""A standby's queries while the primary rebuilds the index.

The objection: in format 5 a standby has no cache for an index REINDEXed on the primary, so its
queries take sequential scans until it makes one. This measures what a client of the standby
sees. A primary and a streaming standby of `--rows` rows of Cohere 1M (halfvec(768)); clients
query the standby at a fixed rate (`--rate` a second in all, LIMIT 10, `calipers.recall` 0.95,
`statement_timeout` 1 s), each query timed from the moment it was due, so a query that waits
behind a slow one counts its wait. After `--settle` seconds the primary runs
`REINDEX INDEX CONCURRENTLY`; the clients go on until the standby's p99 has been under 50 ms for
30 s, or `--after` seconds after the REINDEX. Every second is logged: queries due, answered,
timed out, failed, p50 and p99 of those answered.

    VECBENCH_PG=/root/vecbench/pg-fold python lab/vec/standby_reindex.py [--variant preload|nopreload|codes_in_pages]

Variants: `preload` (`calipers.preload = on` on the standby, as the README recommends); `nopreload`
(the first query after the swap starts the cache's rebuild); `codes_in_pages` (the index keeps
its codes in its pages, so the standby makes its cache from the WAL it replays). Loopback only;
the nodes live under STANDBY_DIR (/root/vecbench/standby) and are removed at the end.
"""
import argparse, os, shutil, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset, log
import ops
from ops import SPAWN, cache_files, copy_rows, own, pg, running

DIR = Path(os.environ.get("STANDBY_DIR", "/root/vecbench/standby")).resolve()
P, S = (DIR / "primary", 28990), (DIR / "standby", 28991)
T, IDX = "items", "items_calipers"


def conf(port, preload):
    return (f"listen_addresses = 'localhost'\nunix_socket_directories = ''\nport = {port}\nshared_buffers = 256MB\n"
            "maintenance_work_mem = 1GB\nmax_connections = 40\njit = off\nwal_level = replica\nmax_wal_senders = 4\n"
            "max_wal_size = 512MB\nmin_wal_size = 64MB\nwal_keep_size = 256MB\nhot_standby = on\nhot_standby_feedback = on\n"
            "max_worker_processes = 16\nshared_preload_libraries = 'pg_calipers'\n"
            f"calipers.preload = {'on' if preload else 'off'}\nlog_line_prefix = '%m [%p] %b '\n")


def drop(node):
    if node[0].exists():
        if running(node):
            ops.stop(node, "immediate")
        shutil.rmtree(node[0], ignore_errors=True)


def ci(node):
    return f"host=localhost port={node[1]} user=bench dbname=postgres"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=300_000)
    ap.add_argument("--rate", type=float, default=100)
    ap.add_argument("--clients", type=int, default=4)
    ap.add_argument("--settle", type=float, default=20)
    ap.add_argument("--after", type=float, default=240)
    ap.add_argument("--variant", choices=["preload", "nopreload", "codes_in_pages"], default="preload")
    ap.add_argument("--rebuild-wait", default="0", help="calipers.rebuild_wait on the standby (e.g. 30s): its queries wait for the cache, and leave the CPU to the rebuild")
    ap.add_argument("--timeout", default="1s", help="the clients' statement_timeout")
    ap.add_argument("--probe", action="store_true", help="print the standby's backends (state, wait event, statement age) every 0.5 s after the REINDEX")
    a = ap.parse_args()
    ds = Dataset("cohere-1m")
    n = a.rows
    DIR.mkdir(parents=True, exist_ok=True)
    own(DIR)
    for node in (S, P):
        drop(node)
    try:
        pg("initdb", "-D", P[0], "-U", "bench", "--no-sync", "-A", "trust")
        with open(P[0] / "postgresql.conf", "a") as f:
            f.write(conf(P[1], True))
        with open(P[0] / "pg_hba.conf", "a") as f:
            f.write("host replication bench 127.0.0.1/32 trust\nhost replication bench ::1/128 trust\n")
        ops.start(P)
        with ops.connect(P) as c:
            c.execute("CREATE EXTENSION vector")
            c.execute("CREATE EXTENSION pg_calipers")
            c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding halfvec({ds.d}))")
            c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
            copy_rows(c, np.arange(n, dtype=np.int32), np.asarray(ds.base[:n]), half=True)
            opts = " WITH (codes_in_pages = true)" if a.variant == "codes_in_pages" else ""
            t0 = time.time()
            c.execute(f"CREATE INDEX {IDX} ON {T} USING calipers (embedding halfvec_cosine_ops){opts}")
            build = time.time() - t0
            c.execute(f"VACUUM ANALYZE {T}")
            c.execute("CHECKPOINT")
        print(f"primary: {n} rows, build {build:.1f} s", flush=True)
        pg("pg_basebackup", "-h", "localhost", "-p", P[1], "-U", "bench", "-D", S[0], "-X", "stream", "-c", "fast", "-R")
        with open(S[0] / "postgresql.auto.conf", "a") as f:
            f.write(conf(S[1], a.variant != "nopreload"))
            f.write(f"calipers.rebuild_wait = '{a.rebuild_wait}'\n")
        own(S[0] / "postgresql.auto.conf")
        ops.start(S)
        # the standby's cache (a base backup carries the primary's file) and a warm table
        with ops.connect(S) as c:
            c.execute("SET calipers.recall = 0.95")
            q = ds.queries[0]
            for _ in range(3):
                c.execute(f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10", ("[" + ",".join(map(str, q)) + "]",)).fetchall()
        with ops.connect(P) as c:
            c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
            c.execute(f"SELECT pg_prewarm('{T}')")
        time.sleep(2)
        with ops.connect(S) as c:
            c.execute(f"SELECT pg_prewarm('{T}')")
        files0 = {f[0] for f in cache_files(S[0])}

        queries = ds.queries[: 1000]
        out = SPAWN.Queue()
        # clients run in processes until stop_at, which the main loop pulls in when it is done
        stop_at = SPAWN.Value("d", time.time() + a.settle + a.after + 600)
        procs = [SPAWN.Process(target=client_until, args=(i, a.clients, a.rate, queries, stop_at, out, a.timeout)) for i in range(a.clients)]
        for p in procs:
            p.start()
        time.sleep(a.settle)
        events = {}
        events["reindex_start"] = time.time()
        with ops.connect(P) as c:
            c.execute(f"REINDEX INDEX CONCURRENTLY {IDX}")
        events["reindex_end"] = time.time()
        with ops.connect(P) as c:
            lsn = c.execute("SELECT pg_current_wal_lsn()").fetchone()[0]
        # when the standby has replayed the swap, and when its new cache file appears
        replayed = ready = None
        t_limit = events["reindex_end"] + a.after
        while time.time() < t_limit:
            if replayed is None:
                with ops.connect(S) as c:
                    if c.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)).fetchone()[0]:
                        replayed = time.time()
            if ready is None:
                new = [f for f in cache_files(S[0]) if f[0] not in files0 and not f[4]]
                if new:
                    ready = time.time()
            if replayed and ready and time.time() > max(replayed, ready) + 30:
                break
            if a.probe and (ready is None or time.time() < ready + 3):
                with ops.connect(S) as c:
                    for r in c.execute("SELECT pid, backend_type, state, wait_event_type, wait_event, round(extract(epoch FROM now() - query_start)::numeric, 1), left(query, 40) "
                                       "FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND (state = 'active' OR backend_type NOT IN ('client backend')) "
                                       "AND backend_type NOT IN ('checkpointer', 'background writer', 'walwriter', 'logical replication launcher', 'io worker', 'archiver')").fetchall():
                        print(f"probe {time.time() - events['reindex_start']:6.1f}", *r, sep="\t", flush=True)
                time.sleep(0.3)
            time.sleep(0.2)
        events["standby_replayed"] = replayed
        events["standby_new_cache"] = ready
        stop_at.value = time.time()
        rows = []
        for _ in procs:
            rows += out.get()
        for p in procs:
            p.join()
    finally:
        for node in (S, P):
            if node[0].exists() and running(node):
                ops.stop(node, "fast")
        # the standby's rebuild, as its log tells it (the phase times are in the line that ends it)
        if (S[0] / "server.log").exists():
            for line in [x.rstrip() for x in open(S[0] / "server.log", errors="replace") if "calipers:" in x][-12:]:
                print("standby log:", line, flush=True)
    # per second, from the REINDEX's start
    t0 = events["reindex_start"]
    rows.sort()
    secs = {}
    for due, lat, kind in rows:
        s = int(np.floor(due - t0))
        secs.setdefault(s, []).append((lat, kind))
    print("event times from the REINDEX's start (s):", {k: (round(v - t0, 1) if v else None) for k, v in events.items()})
    print("second  due  ok  timeout  other  p50_ms  p99_ms")
    bad = []
    for s in sorted(secs):
        v = secs[s]
        lat = [x for x, k in v if k == "ok"]
        to = sum(k == "timeout" for _, k in v)
        other = sum(k not in ("ok", "timeout") for _, k in v)
        p50 = np.percentile(lat, 50) * 1e3 if lat else float("nan")
        p99 = np.percentile(lat, 99) * 1e3 if lat else float("nan")
        if s >= -a.settle + 2:
            print(f"{s:6d} {len(v):4d} {len(lat):3d} {to:8d} {other:6d} {p50:7.1f} {p99:7.1f}")
        if to or other or (lat and p99 > 50) or not lat:
            bad.append(s)
    before = [x for due, x, k in rows if k == "ok" and due < t0]
    base_p99 = np.percentile(before, 99) * 1e3 if before else float("nan")
    after = [r for r in rows if r[0] >= t0]
    total_to = sum(k == "timeout" for _, _, k in after)
    total_other = sum(k not in ("ok", "timeout") for _, _, k in after)
    slow = sum(1 for _, x, k in after if k == "ok" and x > 0.05)
    window = (max(bad) - min(bad) + 1) if bad else 0
    log("standby_reindex", f"cohere-1m[:{n}]/halfvec", build=os.environ.get("RUN_LABEL", ops.PGROOT.name), variant=a.variant, rows=n, rate=a.rate, clients=a.clients, rebuild_wait=a.rebuild_wait, timeout=a.timeout,
        reindex_s=f"{events['reindex_end'] - t0:.1f}",
        replayed_s=f"{events['standby_replayed'] - t0:.1f}" if events["standby_replayed"] else "none",
        new_cache_s=f"{events['standby_new_cache'] - t0:.1f}" if events["standby_new_cache"] else "none",
        p99_before_ms=f"{base_p99:.1f}", seconds_bad=len(bad), first_bad=min(bad) if bad else "", last_bad=max(bad) if bad else "",
        due_after=len(after), timeouts=total_to, failed=total_other, over_50ms=slow)
    for node in (S, P):
        drop(node)


def client_until(cid, nc, rate, queries, stop_at, out, timeout="1s"):
    """`client`, stopping at stop_at (a shared value the main process can pull in)."""
    rows = []
    with psycopg.connect(ci(S), autocommit=True) as c:
        c.execute(f"SET statement_timeout = '{timeout}'")
        c.execute("SET calipers.recall = 0.95")
        cur = c.cursor(binary=True)
        sql = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
        lit = ["[" + ",".join(f"{x:.6g}" for x in q) + "]" for q in queries]
        gap = nc / rate
        due = time.time() + cid * gap / nc
        i = cid
        while due < stop_at.value:
            now = time.time()
            if now < due:
                time.sleep(due - now)
            try:
                cur.execute(sql, (lit[i % len(lit)],)).fetchall()
                rows.append((due, time.time() - due, "ok"))
            except psycopg.errors.QueryCanceled:
                rows.append((due, None, "timeout"))
            except psycopg.Error as e:
                rows.append((due, None, type(e).__name__))
            i += nc
            due += gap
    out.put(rows)


if __name__ == "__main__":
    main()
