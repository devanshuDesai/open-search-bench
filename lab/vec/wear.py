"""Write volume under steady writes: the bytes each engine makes the server write.

The objection: a calipers fold writes the whole cache file again, so under steady writes calipers
writes far more bytes, and wears an SSD faster, than an index that changes its pages in place.

One throwaway cluster of the benchmark's build ($VECBENCH_PG), on loopback port WEAR_PORT, in
WEAR_DIR, durable as a production server is: fsync, synchronous_commit and full_page_writes on,
wal_level replica, checkpoint_timeout WEAR_CKPT, max_wal_size WEAR_MAX_WAL. For each engine named:

  setup   a table w (id int PRIMARY KEY, embedding halfvec) of the first BASE rows of Cohere 1M,
          autovacuum off for w; the engine's vector index (none: the primary key only); VACUUM;
          CHECKPOINT. Then the counters are read.
  writes  for DURATION_S seconds, WRITERS clients together insert RATE new rows a second (rows
          BASE.. of the dataset, each used once) and delete RATE rows a second, each a random
          live row, one row a transaction. VACUUM w runs every VACUUM_S seconds.
  end     the writers stop; VACUUM w; CHECKPOINT. Then the counters are read again.

Counted from setup's end to the end (writes, vacuums and the closing checkpoint):
  wal_bytes, wal_fpi          pg_stat_wal
  relation bytes written      pg_stat_io, objects relation and temp relation, write_bytes, every
                              backend type (the table, its indexes, temporary files of relations)
  cache bytes written         files under $PGDATA/pg_calipers, polled every 0.05 s: for each file
                              (inode), the largest size it reached, less its size at the start
                              (a fold faster than the poll is missed: compare folds times the
                              cache's size, logged too)
  device bytes written        /proc/diskstats sectors written on WEAR_DIR's device (none on tmpfs)
and the folds (calipers), checkpoints, vacuum times, and the sizes of the table and index.

The engine "none" has no vector index: the bytes the table, its primary key and the WAL cost alone.

Usage: python -I lab/vec/wear.py engine ...   (engines: calipers hnsw vchordrq none)
"""
import os, random, subprocess, sys, threading, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).parent))
from common import Dataset, log

BIN = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-bench")).expanduser().resolve() / "18.7" / "bin"
DIR = Path(os.environ.get("WEAR_DIR", "/dev/shm/wear"))
PORT = int(os.environ.get("WEAR_PORT", "28971"))
DS = os.environ.get("WEAR_DS", "cohere-1m")
BASE = int(os.environ.get("WEAR_BASE", "800000"))
RATE = float(os.environ.get("WEAR_RATE", "100"))  # rows inserted a second, and rows deleted a second
WRITERS = int(os.environ.get("WEAR_WRITERS", "4"))
DURATION_S = float(os.environ.get("WEAR_DURATION_S", "1800"))
VACUUM_S = float(os.environ.get("WEAR_VACUUM_S", "600"))
CKPT = os.environ.get("WEAR_CKPT", "5min")
MAX_WAL = os.environ.get("WEAR_MAX_WAL", "4GB")
SB = os.environ.get("WEAR_SB", "1GB")
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []

ENGINES = {
    "calipers": "calipers (embedding halfvec_cosine_ops)",
    "hnsw": "hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)",
    "vchordrq": ("vchordrq (embedding halfvec_cosine_ops) WITH (options = $$\nresidual_quantization = true\nrerank_in_table = true\n"
                 "[build.internal]\nlists = [2000]\nspherical_centroids = true\nbuild_threads = 4\n$$)"),
    "none": None,
}


def pg(*args, check=True):
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def connect(autocommit=True):
    c = psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=autocommit, prepare_threshold=None)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:
        pass
    return c


def setup():
    if DIR.name != "wear":
        sys.exit(f"WEAR_DIR must end in /wear: it is removed at the start and the end ({DIR})")
    if DIR.exists():
        pg("pg_ctl", "-D", DIR, "-m", "immediate", "-w", "stop", check=False)
        subprocess.run(["rm", "-rf", "--", str(DIR)], check=True)
    DIR.mkdir(mode=0o700)
    if AS:
        import shutil
        shutil.chown(DIR, "vecbench", "vecbench")
    pg("initdb", "-D", DIR, "-U", "bench", "--data-checksums")
    with open(DIR / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = {SB}\n"
                "maintenance_work_mem = 4GB\nmax_parallel_maintenance_workers = 3\nmax_parallel_workers_per_gather = 0\n"
                f"wal_level = replica\ncheckpoint_timeout = {CKPT}\nmax_wal_size = {MAX_WAL}\nfsync = on\nsynchronous_commit = on\n"
                "full_page_writes = on\njit = off\nmax_connections = 40\nmax_worker_processes = 16\n"
                "shared_preload_libraries = 'vchord'\nlog_autovacuum_min_duration = 0\nlog_checkpoints = on\n"
                "calipers.replaced_cache_keep = 0\n")
    pg("pg_ctl", "-D", DIR, "-l", DIR / "log", "-w", "start")
    with connect() as c:
        for ext in ("vector", "pg_calipers", "vchord"):
            c.execute(f"CREATE EXTENSION IF NOT EXISTS {ext} CASCADE")


def load(ds, using):
    d = ds.d
    with connect(autocommit=False) as c:
        c.execute("DROP TABLE IF EXISTS w")
        c.execute(f"CREATE TABLE w (id int PRIMARY KEY, embedding halfvec({d})) WITH (autovacuum_enabled = off)")
        row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", d)])
        with c.cursor().copy("COPY w (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
            copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
            for s in range(0, BASE, 50_000):
                x = ds.base[s:min(s + 50_000, BASE)]
                buf = np.empty(len(x), dtype=row)
                buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + 2 * d, d, 0, x
                copy.write(buf.tobytes())
            copy.write(b"\xff\xff")
        c.commit()
    with connect() as c:
        c.execute("VACUUM ANALYZE w")
        t = time.perf_counter()
        if using:
            c.execute(f"CREATE INDEX w_ix ON w USING {using}")
        build_s = time.perf_counter() - t
        c.execute("VACUUM w")
        c.execute("CHECKPOINT")
    return build_s


def device_sectors():
    """Sectors written on WEAR_DIR's device, or None where it has none (tmpfs)."""
    st = os.stat(DIR)
    major, minor = os.major(st.st_dev), os.minor(st.st_dev)
    for line in open("/proc/diskstats"):
        f = line.split()
        if int(f[0]) == major and int(f[1]) == minor:
            return int(f[9])
    return None


def counters(c):
    c.execute("SELECT pg_stat_clear_snapshot()")
    wal = c.execute("SELECT wal_records, wal_fpi, wal_bytes FROM pg_stat_wal").fetchone()
    rel = c.execute("SELECT coalesce(sum(write_bytes), 0), coalesce(sum(extend_bytes), 0) FROM pg_stat_io "
                    "WHERE object IN ('relation', 'temp relation')").fetchone()
    ck = c.execute("SELECT num_timed, num_requested, buffers_written FROM pg_stat_checkpointer").fetchone()
    return {"wal_records": int(wal[0]), "wal_fpi": int(wal[1]), "wal_bytes": int(wal[2]), "rel_write_bytes": int(rel[0]),
            "rel_extend_bytes": int(rel[1]), "ckpt_timed": int(ck[0]), "ckpt_requested": int(ck[1]), "ckpt_buffers": int(ck[2]),
            "device_sectors": device_sectors()}


class CacheWatch:
    """The bytes written to files under $PGDATA/pg_calipers: for each inode, the largest size seen less its size at the start."""
    def __init__(self):
        self.root = DIR / "pg_calipers"
        self.start = self.scan()
        self.top = dict(self.start)
        self.stop = threading.Event()
        self.th = threading.Thread(target=self.run, daemon=True)
        self.th.start()

    def scan(self):
        out = {}
        for dp, _, fs in os.walk(self.root):
            for f in fs:
                try:
                    st = os.stat(os.path.join(dp, f))
                except FileNotFoundError:
                    continue
                out[st.st_ino] = max(out.get(st.st_ino, 0), st.st_size)
        return out

    def run(self):
        while not self.stop.wait(0.05):
            for ino, size in self.scan().items():
                if size > self.top.get(ino, -1):
                    self.top[ino] = size

    def finish(self):
        self.stop.set()
        self.th.join()
        for ino, size in self.scan().items():
            self.top[ino] = max(self.top.get(ino, 0), size)
        return sum(size - self.start.get(ino, 0) for ino, size in self.top.items()), len(set(self.top) - set(self.start))


def run(engine, ds):
    using = ENGINES[engine]
    new_rows = int(RATE * DURATION_S * 1.05)
    if BASE + new_rows > ds.n:
        sys.exit(f"RATE * DURATION_S needs {new_rows} new rows; the dataset has {ds.n - BASE} past BASE")
    build_s = load(ds, using)
    time.sleep(2)  # (the closed connections' statistics reach shared memory)
    with connect() as c:
        size0 = c.execute("SELECT pg_table_size('w'), pg_indexes_size('w')").fetchone()
        fold0 = c.execute("SELECT fold FROM calipers_index_info('w_ix'::regclass)").fetchone()[0] if engine == "calipers" else 0
        cache_files0 = sum(f.stat().st_size for f in (DIR / "pg_calipers").rglob("*") if f.is_file()) if (DIR / "pg_calipers").exists() else 0
        before = counters(c)
    watch = CacheWatch()
    lock = threading.Lock()
    state = {"next": BASE, "ins": 0, "del": 0, "del_miss": 0, "behind_s": 0.0}
    errors, stop = [], threading.Event()
    t0 = time.time()

    def writer(k):
        rng = random.Random(1000 + k)
        c = connect()
        cur = c.cursor(binary=True)
        j = 0
        try:
            while not stop.is_set():
                due = t0 + (j * WRITERS + k) / RATE
                now = time.time()
                if due > now:
                    time.sleep(due - now)
                elif now - due > 1.0:
                    with lock:
                        state["behind_s"] = max(state["behind_s"], now - due)
                if time.time() >= t0 + DURATION_S:
                    break
                with lock:
                    i = state["next"]
                    state["next"] += 1
                cur.execute("INSERT INTO w (id, embedding) VALUES (%s, %s)", (i, HalfVector(ds.base[i])))
                for _ in range(20):  # a random live row: ids not deleted yet, of every row inserted so far
                    victim = rng.randrange(i)
                    if cur.execute("DELETE FROM w WHERE id = %s", (victim,)).rowcount:
                        break
                    with lock:
                        state["del_miss"] += 1
                with lock:
                    state["ins"] += 1
                    state["del"] += 1
                j += 1
        except Exception as e:
            errors.append(str(e).splitlines()[0][:200])
        finally:
            c.close()

    vac = []

    def vacuumer():
        c = connect()
        n = 1
        while not stop.wait(max(0.0, t0 + n * VACUUM_S - time.time())):
            if time.time() >= t0 + DURATION_S - 5:
                break
            t = time.perf_counter()
            c.execute("VACUUM w")
            vac.append(time.perf_counter() - t)
            n += 1
        c.close()

    ws = [threading.Thread(target=writer, args=(k,)) for k in range(WRITERS)]
    vt = threading.Thread(target=vacuumer)
    for th in ws:
        th.start()
    vt.start()
    for th in ws:
        th.join()
    writes_s = time.time() - t0
    stop.set()
    vt.join()
    with connect() as c:
        t = time.perf_counter()
        c.execute("VACUUM w")
        vac.append(time.perf_counter() - t)
        c.execute("CHECKPOINT")
    time.sleep(2)  # (the closed connections' statistics reach shared memory)
    with connect() as c:
        after = counters(c)
        size1 = c.execute("SELECT pg_table_size('w'), pg_indexes_size('w')").fetchone()
        rows = c.execute("SELECT count(*) FROM w").fetchone()[0]
        fold1 = c.execute("SELECT fold FROM calipers_index_info('w_ix'::regclass)").fetchone()[0] if engine == "calipers" else 0
    elapsed = time.time() - t0
    cache_bytes, cache_files = watch.finish()
    cache_files1 = sum(f.stat().st_size for f in (DIR / "pg_calipers").rglob("*") if f.is_file()) if (DIR / "pg_calipers").exists() else 0
    d = {k: (after[k] - before[k]) if after[k] is not None and before[k] is not None else None for k in before}
    changed = state["ins"] + state["del"]
    total = d["wal_bytes"] + d["rel_write_bytes"] + cache_bytes
    mb = lambda b: f"{b / 2**20:.0f}" if b is not None else "na"
    log("wear", DS, engine=engine, base_rows=BASE, rate=f"{RATE:g}", writers=WRITERS, duration_s=f"{writes_s:.0f}", window_s=f"{elapsed:.0f}",
        inserted=state["ins"], deleted=state["del"], delete_misses=state["del_miss"], behind_max_s=f"{state['behind_s']:.1f}",
        writer_errors=len(errors), rows_after=rows, index_build_s=f"{build_s:.1f}", checkpoint_timeout=CKPT, max_wal_size=MAX_WAL,
        vacuums=len(vac), vacuum_s=";".join(f"{v:.1f}" for v in vac), folds=fold1 - fold0,
        wal_mb=mb(d["wal_bytes"]), wal_fpi=d["wal_fpi"], wal_records=d["wal_records"], rel_write_mb=mb(d["rel_write_bytes"]),
        rel_extend_mb=mb(d["rel_extend_bytes"]), cache_write_mb=mb(cache_bytes), cache_files_new=cache_files, cache_mb_at_start=mb(cache_files0), cache_mb_at_end=mb(cache_files1),
        total_mb=mb(total), bytes_per_row_changed=f"{total / max(1, changed):.0f}", device_mb=mb(d["device_sectors"] * 512) if d["device_sectors"] is not None else "na",
        ckpt_timed=d["ckpt_timed"], ckpt_requested=d["ckpt_requested"], ckpt_buffers=d["ckpt_buffers"],
        table_mb_before=mb(size0[0]), table_mb_after=mb(size1[0]), indexes_mb_before=mb(size0[1]), indexes_mb_after=mb(size1[1]))
    for e in errors:
        print(f"writer error: {e}", flush=True)
    with connect() as c:
        c.execute("DROP TABLE w")
        c.execute("CHECKPOINT")


def main():
    engines = sys.argv[1:]
    if not engines or any(e not in ENGINES for e in engines):
        sys.exit(f"usage: wear.py engine ... (from {', '.join(ENGINES)})")
    ds = Dataset(DS)
    setup()
    try:
        for e in engines:
            print(f"== {e} {time.strftime('%H:%M:%S')}", flush=True)
            run(e, ds)
    finally:
        pg("pg_ctl", "-D", DIR, "-m", "fast", "stop", check=False)
        subprocess.run(["rm", "-rf", "--", str(DIR)], check=False)


if __name__ == "__main__":
    main()
