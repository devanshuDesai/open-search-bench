"""A soak: an hour of mixed writes on a primary with a hot standby, with autovacuum on, and exact
answers checked on both all the while.

The objection: short tests miss what goes wrong after hours of folds, vacuums, rebuilds and
replay: a cache that drifts from the table, a standby that falls behind or answers wrongly, files
that pile up, memory that grows.

Two clusters on this machine: a primary (PORT) and a streaming standby of it (PORT + 1, made by
pg_basebackup, hot_standby_feedback on), each with shared_buffers SB, pg_calipers preloaded with
calipers.preload = on (the README's advice for standbys), autovacuum on with a 10 s naptime, and
calipers.replaced_cache_keep = 0. A table of ROWS rows of Cohere 1M and a calipers index.

For SOAK_S seconds:
  writers  WRITERS threads, each a transaction at a time: INSERT of BATCH new rows, DELETE of BATCH
           rows at random, UPDATE of BATCH/2 rows at random to a new vector, then a pause so that
           the writers together change about RATE rows a second. New vectors come from the rows
           of Cohere 1M past ROWS, each used once (no two rows alike, so no ties). A soak that uses
           them all goes on with those rows again, each with its own noise added (a normal draw of
           standard deviation NOISE a coordinate, seeded by the new row's id; a coordinate of a unit
           vector here is about 0.036), so that no two rows are alike then either.
  readers  one a node: the 10 nearest rows to a query at calipers.recall = 0.95, one after another;
           each latency kept.
  checker  every CHECK_S seconds, on each node in one REPEATABLE READ snapshot: 10 queries by the
           index searching every list (calipers.recall = 1) and by a sequential scan; a query
           differs if its 10 distances differ. Then the same 10 at 0.95, scored against the exact
           top 10. Logged with the readers' latencies since the last check, the rows changed, the
           standby's replay lag, the index's size, the cache files and mask files on each node,
           the index's fold number (calipers_index_info: each fold and each vacuum's mask moves it
           on), the rebuilds and autovacuums the logs show, every ERROR, and each backend's memory.
At the end, 100 queries on each node, the row counts of both, and invalid indexes left.

Usage: python -I lab/vec/soak.py
"""
import os, random, re, shutil, subprocess, sys, threading, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import writes as W
from common import log
from pgvector import HalfVector
from pgvector.psycopg import register_vector
import psycopg

ds = W.Dataset(W.DS)
ROOT = Path(os.environ.get("SOAK_ROOT", "~/vecbench")).expanduser()
PDIR, SDIR = ROOT / "soak-p", Path(os.environ.get("SOAK_SROOT", ROOT)).expanduser() / "soak-s"  # (SOAK_SROOT: the standby on another disk)
PORT = int(os.environ.get("SOAK_PORT", "28982"))
ROWS = int(os.environ.get("ROWS", "200000"))
SOAK_S = float(os.environ.get("SOAK_S", "3600"))
CHECK_S = float(os.environ.get("CHECK_S", "60"))
WRITERS = int(os.environ.get("WRITERS", "2"))
BATCH = int(os.environ.get("BATCH", "50"))
RATE = float(os.environ.get("RATE", "300"))  # rows changed a second, all writers together (an hour uses 650k new vectors)
NOISE = float(os.environ.get("NOISE", "0.004"))  # noise a coordinate on new vectors once the rows past ROWS are used up
SB = os.environ.get("SB", "1GB")
WAL_KEEP = os.environ.get("WAL_KEEP", "2GB")  # wal_keep_size and max_wal_size: lower them on a small disk
MAX_WAL = os.environ.get("MAX_WAL", "2GB")
MIN_FREE_MB = int(os.environ.get("MIN_FREE_MB", "1500"))  # end the soak early, with a line that says so, below this much free disk
SQL = "SELECT id, embedding <=> %s AS d FROM s ORDER BY embedding <=> %s LIMIT 10"
NODES = {"primary": (PDIR, PORT), "standby": (SDIR, PORT + 1)}


def connect(node, autocommit=True, vector=True):
    c = psycopg.connect(f"host=localhost port={NODES[node][1]} user=bench dbname=postgres", autocommit=autocommit, prepare_threshold=None)
    if vector:  # (setup's connection comes before CREATE EXTENSION, and copies raw bytes)
        register_vector(c)
    return c


def setup():
    for d in (PDIR, SDIR):
        if d.exists():
            W.pg("pg_ctl", "-D", d, "-m", "immediate", "-w", "stop", check=False)
            subprocess.run(["rm", "-rf", "--", str(d)], check=True)
    import pwd
    owner = pwd.getpwnam("vecbench") if W.AS else None
    for d in (PDIR, SDIR):  # (both made here: the servers' user cannot create a directory under ROOT)
        d.mkdir(mode=0o700)
        if owner:
            os.chown(d, owner.pw_uid, owner.pw_gid)
    W.pg("initdb", "-D", PDIR, "-U", "bench", "--data-checksums")
    with open(PDIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = {SB}\n"
                f"wal_level = replica\nmax_wal_senders = 4\nwal_keep_size = {WAL_KEEP}\nhot_standby = on\nhot_standby_feedback = on\n"
                f"max_wal_size = {MAX_WAL}\nmax_connections = 40\nmax_worker_processes = 16\njit = off\n"
                "shared_preload_libraries = 'pg_calipers'\ncalipers.preload = on\ncalipers.replaced_cache_keep = 0\n"
                "autovacuum_naptime = 10s\nlog_autovacuum_min_duration = 0\nlog_line_prefix = '%m [%p] %b '\n")
    with open(PDIR / "pg_hba.conf", "a") as f:
        f.write("host replication bench 127.0.0.1/32 trust\n")
    W.pg("pg_ctl", "-D", PDIR, "-l", PDIR / "log", "-w", "start")
    with connect("primary", vector=False) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_calipers")
        c.execute(f"CREATE TABLE s (id int PRIMARY KEY, embedding halfvec({ds.d}))")
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", ds.d)])
        with c.cursor().copy("COPY s (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
            copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
            for a in range(0, ROWS, 50_000):
                x = ds.base[a:min(a + 50_000, ROWS)]
                buf = np.empty(len(x), dtype=row)
                buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(a, a + len(x)), 4 + 2 * ds.d, ds.d, 0, x
                copy.write(buf.tobytes())
            copy.write(b"\xff\xff")
        c.execute("VACUUM ANALYZE s")
        t = time.perf_counter()
        c.execute("CREATE INDEX s_ix ON s USING calipers (embedding halfvec_cosine_ops)")
        build_s = time.perf_counter() - t
        c.execute("CHECKPOINT")
    W.pg("pg_basebackup", "-h", "localhost", "-p", PORT, "-U", "bench", "-D", SDIR, "-X", "stream", "-c", "fast", "-R")
    with open(SDIR / "postgresql.conf", "a") as f:
        f.write(f"port = {PORT + 1}\n")
    (SDIR / "log").unlink(missing_ok=True)
    W.pg("pg_ctl", "-D", SDIR, "-l", SDIR / "log", "-w", "start")
    return build_s


class Pool:
    """New row ids, each used once, from ROWS on; vec(j) is row j's vector."""
    def __init__(self):
        self.next, self.lock = ROWS, threading.Lock()

    def take(self, n):
        with self.lock:
            a = self.next
            self.next += n
        return a


def vec(j):
    """The vector of new row j: Cohere 1M's row j while there is one, then the rows past ROWS again, each with
    noise seeded by j (no two alike)."""
    if j < ds.n:
        return HalfVector(ds.base[j])
    v = np.asarray(ds.base[ROWS + (j - ROWS) % (ds.n - ROWS)], dtype=np.float32)
    return HalfVector(v + np.random.default_rng(j).normal(0.0, NOISE, v.shape).astype(np.float32))


def writer(k, pool, stop, counts, errors):
    rng = random.Random(k)
    c = connect("primary", autocommit=False)
    pause = WRITERS * 2.5 * BATCH / RATE  # (each transaction changes 2.5 BATCH rows)
    while not stop.is_set():
        t0 = time.perf_counter()
        try:
            a = pool.take(BATCH + BATCH // 2)
            hi = pool.next
            with c.cursor() as cur:
                cur.executemany("INSERT INTO s VALUES (%s, %s)", [(a + i, vec(a + i)) for i in range(BATCH)])
                cur.execute("DELETE FROM s WHERE id = ANY(%s)", ([rng.randrange(hi) for _ in range(BATCH)],))
                ids = [rng.randrange(hi) for _ in range(BATCH // 2)]
                cur.executemany("UPDATE s SET embedding = %s WHERE id = %s", [(vec(a + BATCH + i), ids[i]) for i in range(BATCH // 2)])
            c.commit()
            counts[k] += 2 * BATCH + BATCH // 2
        except psycopg.Error as e:
            c.rollback()
            errors.append(f"writer: {str(e).splitlines()[0][:120]}")
        time.sleep(max(0.0, pause - (time.perf_counter() - t0)))
    c.close()


def reader(node, stop, lat, errors):
    qs = ds.queries.astype(np.float32)
    c = connect(node)
    c.execute("SET calipers.recall = 0.95")
    cur = c.cursor(binary=True)
    i = 0
    while not stop.is_set():
        v = HalfVector(qs[i % len(qs)])
        i += 1
        t = time.perf_counter()
        try:
            cur.execute(SQL, (v, v)).fetchall()
            lat.append((time.perf_counter() - t) * 1e3)
        except psycopg.Error as e:
            errors.append(f"{node} reader: {str(e).splitlines()[0][:120]}")
            c = connect(node)
            c.execute("SET calipers.recall = 0.95")
            cur = c.cursor(binary=True)
    c.close()


def check(node, queries):
    """(queries whose exact index answer differs from a sequential scan's, mean recall at 0.95) in one snapshot."""
    c = connect(node, autocommit=False)
    c.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    try:
        cur = c.cursor(binary=True)
        diff, rec = 0, []
        for q in queries:
            v = HalfVector(q)
            c.execute("SET LOCAL enable_seqscan = off")
            c.execute("SET LOCAL calipers.recall = 1")
            a = cur.execute(SQL, (v, v)).fetchall()
            c.execute("SET LOCAL calipers.recall = 0.95")
            approx = cur.execute(SQL, (v, v)).fetchall()
            c.execute("SET LOCAL enable_seqscan = on")
            c.execute("SET LOCAL enable_indexscan = off")
            c.execute("SET LOCAL enable_bitmapscan = off")
            b = cur.execute(SQL, (v, v)).fetchall()
            c.execute("SET LOCAL enable_indexscan = on")
            c.execute("SET LOCAL enable_bitmapscan = on")
            diff += len(a) != len(b) or any(abs(x[1] - y[1]) > 1e-6 for x, y in zip(a, b))
            rec.append(len({r[0] for r in approx} & {r[0] for r in b}) / max(1, len(b)))
        c.rollback()
        plan = "\n".join(r[0] for r in c.execute("EXPLAIN " + SQL.replace("%s", "'[%s]'::halfvec" % ",".join(["0.1"] * ds.d))))
        return diff, float(np.mean(rec)), "s_ix" in plan
    finally:
        c.close()


def node_state(node):
    d = NODES[node][0]
    text = (d / "log").read_text(errors="replace")
    caches = [p for p in (d / "pg_calipers").rglob("*.seg")] if (d / "pg_calipers").exists() else []
    masks = [p for p in (d / "pg_calipers").rglob("*.mask")] if (d / "pg_calipers").exists() else []
    return dict(text=text, caches=len(caches), cache_mb=sum(p.stat().st_size for p in caches) >> 20, masks=len(masks))


def backend_mem(node):
    """The largest anonymous memory (MB) of a process of the node's server (its postmaster's children)."""
    master = (NODES[node][0] / "postmaster.pid").read_text().split()[0]
    big = 0
    for pid in subprocess.run(["pgrep", "-P", master], capture_output=True, text=True).stdout.split():
        try:
            m = re.search(r"Anonymous:\s+(\d+) kB", Path(f"/proc/{pid}/smaps_rollup").read_text())
        except OSError:
            continue
        big = max(big, int(m.group(1)) >> 10 if m else 0)
    return big


def count(text, pattern):
    return len(re.findall(pattern, text))


def main():
    build_s = setup()
    pool, stop, errors = Pool(), threading.Event(), []
    counts = [0] * WRITERS
    lat = {"primary": [], "standby": []}
    threads = [threading.Thread(target=writer, args=(k, pool, stop, counts, errors)) for k in range(WRITERS)]
    threads += [threading.Thread(target=reader, args=(n, stop, lat[n], errors)) for n in NODES]
    for t in threads:
        t.start()
    qs = ds.queries[100:]
    t0, last_changed, seen_errors = time.time(), 0, 0
    try:
        while time.time() - t0 < SOAK_S:
            time.sleep(CHECK_S)
            queries = qs[np.random.default_rng(int(time.time())).choice(len(qs), 10, replace=False)]
            free_mb = shutil.disk_usage(PDIR).free >> 20
            if free_mb < MIN_FREE_MB:
                log("soak", W.DS, build=W.LABEL, t_s=f"{time.time() - t0:.0f}", stopped_early=f"free disk {free_mb} MB < MIN_FREE_MB {MIN_FREE_MB}")
                break
            row = dict(build=W.LABEL, rows0=ROWS, t_s=f"{time.time() - t0:.0f}", free_mb=free_mb)
            with connect("primary") as c:
                lsn = c.execute("SELECT pg_current_wal_lsn()").fetchone()[0]
                row.update(rows=c.execute("SELECT count(*) FROM s").fetchone()[0],
                           index_mb=c.execute("SELECT pg_relation_size('s_ix') >> 20").fetchone()[0],
                           table_mb=c.execute("SELECT pg_table_size('s') >> 20").fetchone()[0],
                           fold=c.execute("SELECT fold FROM calipers_index_info('s_ix'::regclass)").fetchone()[0])
            with connect("standby") as c:
                row["lag_mb"] = c.execute("SELECT greatest(0, round((%s::pg_lsn - pg_last_wal_replay_lsn()) / 1048576, 1))", (lsn,)).fetchone()[0]
            changed = sum(counts)
            row["changed_per_s"] = f"{(changed - last_changed) / CHECK_S:.0f}"
            last_changed = changed
            for n in NODES:
                diff, rec, planned = check(n, queries)
                l = np.array(lat[n][:]) if lat[n] else np.array([0.0])
                lat[n].clear()
                st = node_state(n)
                row.update({f"{n[0]}_differ": diff, f"{n[0]}_recall": f"{rec:.3f}", f"{n[0]}_index_plan": planned,
                            f"{n[0]}_ms_p50": f"{np.median(l):.2f}", f"{n[0]}_ms_p99": f"{np.percentile(l, 99):.2f}",
                            f"{n[0]}_queries": len(l), f"{n[0]}_caches": st["caches"], f"{n[0]}_cache_mb": st["cache_mb"], f"{n[0]}_masks": st["masks"],
                            f"{n[0]}_errors": count(st["text"], r"\bERROR:"), f"{n[0]}_panics": count(st["text"], r"PANIC|terminated by signal"),
                            f"{n[0]}_max_anon_mb": backend_mem(n)})
            ptext = (PDIR / "log").read_text(errors="replace")
            row.update(rebuilds=count(ptext, "rebuilt it with REINDEX"), autovacuums=count(ptext, r"automatic vacuum of table \"postgres.public.s\""),
                       client_errors=len(errors) - seen_errors, last_error=errors[-1][:100] if len(errors) > seen_errors else "")
            seen_errors = len(errors)
            log("soak", W.DS, **row)
    finally:
        stop.set()
        for t in threads:
            t.join()
    final = dict(build=W.LABEL, rows0=ROWS, t_s="end", build_s=f"{build_s:.1f}", changed=sum(counts), new_vectors_used=pool.next - ROWS)
    time.sleep(10)
    with connect("primary") as c:
        lsn = c.execute("SELECT pg_current_wal_lsn()").fetchone()[0]
        final["p_rows"] = c.execute("SELECT count(*) FROM s").fetchone()[0]
        final["invalid_indexes"] = c.execute("SELECT count(*) FROM pg_index WHERE NOT indisvalid").fetchone()[0]
    with connect("standby") as c:
        for _ in range(120):
            if c.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)).fetchone()[0]:
                break
            time.sleep(1)
        final["s_rows"] = c.execute("SELECT count(*) FROM s").fetchone()[0]
    for n in NODES:
        diff, rec, planned = check(n, ds.queries[:100])
        final.update({f"{n[0]}_differ_of_100": diff, f"{n[0]}_recall": f"{rec:.4f}", f"{n[0]}_index_plan": planned})
    final["client_errors_all"] = len(errors)
    final["distinct_errors"] = "; ".join(sorted(set(e[:80] for e in errors))[:3])
    log("soak", W.DS, **final)
    for d in (SDIR, PDIR):
        W.pg("pg_ctl", "-D", d, "-m", "fast", "-w", "stop", check=False)


if __name__ == "__main__":
    main()
