"""Latency while another job reads many gigabytes of files: a nightly backup on the same server (round 18, objection 4).

The objection: "calipers's cache is a memory-mapped file outside shared_buffers, and nothing locks it in memory. Put it
on our OLTP server and the nightly pg_basebackup, or a big sequential scan, pushes it out of the page cache. HNSW's
pages are in shared_buffers, where a backup's reads do not go."

The table and indexes are contend.py's: `cohere_1m_s` (Cohere 1M as halfvec(768) in the row) on pg-fold, whose HNSW
(m 16, ef_construction 200), VectorChord and calipers indexes all fit in pg-fold's 4 GB of shared_buffers, the table in
the page cache. For each engine and setting, in turn: the other indexes are marked invalid (as contend.py does), the
table is read into the page cache and the index prewarmed (pg_prewarm; calipers_prewarm for calipers's cache file), the
plan is checked, and recall is measured over 200 queries. Then CLIENTS client processes send queries one after
another:
  1. alone, SECONDS;
  2. while one process reads READ_GB of other files with 1 MiB read() calls, as a file-level backup (pg_basebackup,
     pgBackRest, tar) does, and as fast as the disk gives them: the data files of the stopped pg10m cluster (Cohere
     10M), dropped from the page cache first (posix_fadvise DONTNEED), so that each read brings in new pages;
  3. after the read, with no prewarm: two windows of SECONDS.
Logged per phase: median, p95, p99, p99.9, the slowest query, the queries over 100 ms, queries a second, and the
major page faults of the client backends per query
(from /proc/PID/stat). Also logged: the share of calipers's cache file in the page cache before and after the read
(mincore), and the read's rate. Linux since 6.3 ignores the accessed bits of a map marked MADV_RANDOM when it frees
pages (vma_has_recency), and pg_calipers marks its deeper levels so: they are expected to leave memory first.

    VECBENCH_PG=/root/vecbench/pg-fold python -I lab/vec/neighbor.py   (the server running on port 28900)
"""
import ctypes, mmap
import multiprocessing as mp
import os, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

PORT = int(os.environ.get("PORT", "28900"))
T = os.environ.get("TABLE", "cohere_1m_s")
CLIENTS = int(os.environ.get("CLIENTS", "2"))
SECONDS = float(os.environ.get("SECONDS", "20"))
READ_GB = float(os.environ.get("READ_GB", "16"))
READ_MAX = float(os.environ.get("READ_MAX", "300"))
READ_DIR = Path(os.environ.get("READ_DIR", "/root/vecbench/pg10m/base"))
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
SPAWN = mp.get_context("spawn")
SETTINGS = [
    ("calipers", "calipers.probes=512"),
    ("hnsw", "hnsw.ef_search=160"),
    ("vchordrq", "vchordrq.probes=160;vchordrq.epsilon=1.9"),
    ("calipers", "calipers.probes=0;calipers.recall=1"),
]
if os.environ.get("SETTINGS"):  # engine|setting pairs, comma-separated, as SETTINGS above
    SETTINGS = [tuple(x.split("|", 1)) for x in os.environ["SETTINGS"].split(",")]
SETTINGS = [s for s in SETTINGS if not os.environ.get("ENGINES") or s[0] in os.environ["ENGINES"].split(",")]
SQL = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"


def text(v):
    return v.decode() if isinstance(v, bytes) else v  # (pg-fold's database is SQL_ASCII: some text comes back as bytes)


def connect():
    c = psycopg.connect(DSN, autocommit=True, prepare_threshold=None)
    c.execute("SET client_encoding = 'UTF8'")
    return c


def apply(c, setting):
    for s in setting.split(";"):
        k, v = s.split("=", 1)
        c.execute(f"SET {k} = {v}")
    c.execute("SET enable_seqscan = off")


def majflt(pid):
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[9])  # (field 12, majflt)


def client(setting, texts, offset, stop_at, out):
    c = connect()
    apply(c, setting)
    pid = c.execute("SELECT pg_backend_pid()").fetchone()[0]
    cur = c.cursor()
    for i in range(5):
        cur.execute(SQL, (texts[(offset + i) % len(texts)],), prepare=True).fetchall()
    f0 = majflt(pid)
    lat, i = [], offset
    while time.time() < stop_at.value:
        t0 = time.perf_counter()
        cur.execute(SQL, (texts[i % len(texts)],), prepare=True).fetchall()
        lat.append(time.perf_counter() - t0)
        i += 7
    out.put((lat, majflt(pid) - f0))


def files_to_read():
    fs = sorted((p for p in READ_DIR.rglob("*") if p.is_file()), key=lambda p: -p.stat().st_size)
    out, total = [], 0
    for p in fs:
        if total >= READ_GB * 2**30:
            break
        out.append(p)
        total += p.stat().st_size
    return out, total


def drop(files):
    for p in files:
        fd = os.open(p, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


def reader(files, done, read_bytes):
    buf = bytearray(1 << 20)
    n = 0
    for p in files:
        with open(p, "rb", buffering=0) as f:
            while k := f.readinto(buf):
                n += k
                read_bytes.value = n
    read_bytes.value = n
    done.value = 1


def resident(path):
    """The share of the file's pages in the page cache (mincore over a map this process never touches)."""
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    fd = os.open(path, os.O_RDONLY)
    try:
        size = os.fstat(fd).st_size
        addr = libc.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
        if addr in (None, ctypes.c_void_p(-1).value):
            return None
        pages = (size + 4095) // 4096
        vec = (ctypes.c_ubyte * pages)()
        rc = libc.mincore(ctypes.c_void_p(addr), size, vec)
        libc.munmap(ctypes.c_void_p(addr), size)
        return None if rc else sum(b & 1 for b in vec) / pages
    finally:
        os.close(fd)


def run_clients(setting, texts, stop_at):
    out = SPAWN.Queue()
    procs = [SPAWN.Process(target=client, args=(setting, texts, 101 * j, stop_at, out)) for j in range(CLIENTS)]
    for p in procs:
        p.start()
    return procs, out


def gather(procs, out, seconds):
    lat, faults = [], 0
    for _ in procs:
        l, f = out.get()
        lat += l
        faults += f
    for p in procs:
        p.join()
    a = np.array(lat) * 1000
    return {"median": float(np.median(a)), "p95": float(np.percentile(a, 95)), "p99": float(np.percentile(a, 99)),
            "p999": float(np.percentile(a, 99.9)), "max": float(a.max()), "over100": int((a > 100).sum()),
            "qps": len(a) / seconds, "n": len(a), "majflt_per_query": faults / max(len(a), 1)}


def timed(setting, texts, seconds):
    stop_at = SPAWN.Value("d", time.time() + seconds)
    procs, out = run_clients(setting, texts, stop_at)
    return gather(procs, out, seconds)


def during_read(setting, texts, files):
    drop(files)
    done, read_bytes = SPAWN.Value("i", 0), SPAWN.Value("q", 0)
    stop_at = SPAWN.Value("d", time.time() + READ_MAX + 60)
    procs, out = run_clients(setting, texts, stop_at)
    time.sleep(2)  # (the clients connected and warm)
    t0 = time.time()
    r = SPAWN.Process(target=reader, args=(files, done, read_bytes))
    r.start()
    while not done.value and time.time() - t0 < READ_MAX:
        time.sleep(0.2)
    took = time.time() - t0
    stop_at.value = time.time()
    if r.is_alive():
        r.terminate()
    r.join()
    res = gather(procs, out, took + 2)
    res["read_gb"] = read_bytes.value / 2**30
    res["read_seconds"] = took
    return res


def main():
    ds = Dataset("cohere-1m")
    Q = np.asarray(ds.queries, dtype=np.float32)
    texts = ["[" + ",".join(f"{x:.6g}" for x in q) + "]" for q in Q]
    gt = np.asarray(ds.gt)[:, :10]
    files, total = files_to_read()
    c = connect()
    n = c.execute(f"SELECT count(*) FROM {T}").fetchone()[0]
    datadir = Path(text(c.execute("SHOW data_directory").fetchone()[0]))
    dboid = c.execute("SELECT oid FROM pg_database WHERE datname = current_database()").fetchone()[0]
    print(f"{T}: {n} rows; shared_buffers {text(c.execute('SHOW shared_buffers').fetchone()[0])}; "
          f"read: {len(files)} files, {total / 2**30:.1f} GB under {READ_DIR}", flush=True)
    idx = {text(am): text(name) for name, am in c.execute(
        "SELECT x.relname, a.amname FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid JOIN pg_am a ON a.oid = x.relam "
        "WHERE i.indrelid = %s::regclass AND a.amname IN ('calipers', 'hnsw', 'vchordrq')", (T,)).fetchall()}
    allidx = [text(r[0]) for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall()]
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    try:
        for engine, setting in SETTINGS:
            own = idx[engine]
            others = [x for x in allidx if x != own]
            c.execute(flip, (True, allidx))
            c.execute(flip, (False, others))
            c.execute(f"SELECT pg_prewarm('{T}', 'read')")
            cache = None
            if engine == "calipers":
                c.execute("SELECT calipers_prewarm(%s::regclass::oid)", (own,))
                name = text(c.execute("SELECT cache_file FROM calipers_index_info(%s::regclass)", (own,)).fetchone()[0])
                cache = next((p for p in [datadir / "pg_calipers" / str(dboid) / name] if p.exists()), None)
            else:
                c.execute("SELECT pg_prewarm(%s::regclass)", (own,))
            apply(c, setting)
            plan = " ".join(text(r[0]) for r in c.execute("EXPLAIN " + SQL, (texts[0],)).fetchall())
            assert own in plan, plan
            found = 0
            for i in range(200):
                ids = [r[0] for r in c.execute(SQL, (texts[i],)).fetchall()]
                found += len(set(ids) & set(gt[i].tolist()))
            recall = found / 2000
            c.execute("RESET ALL")
            res = {}
            before = resident(cache) if cache else None
            res["alone"] = timed(setting, texts, SECONDS)
            res["reading"] = during_read(setting, texts, files)
            after = resident(cache) if cache else None
            res["after1"] = timed(setting, texts, SECONDS)
            res["after2"] = timed(setting, texts, SECONDS)
            later = resident(cache) if cache else None
            rd = res["reading"]
            print(f"{engine} {setting}: recall {recall:.4f}; read {rd['read_gb']:.1f} GB in {rd['read_seconds']:.1f} s; "
                  + (f"cache resident {before:.3f} -> {after:.3f} -> {later:.3f}; " if cache else "")
                  + "; ".join(f"{k} median {v['median']:.3f} p95 {v['p95']:.3f} p99 {v['p99']:.3f} p99.9 {v['p999']:.1f} "
                              f"max {v['max']:.1f} over 100 ms {v['over100']} of {v['n']} q/s {v['qps']:.0f} "
                              f"majflt/q {v['majflt_per_query']:.2f}" for k, v in res.items()), flush=True)
            log("neighbor", f"cohere-1m/{T}", engine=engine, setting=setting, recall=f"{recall:.4f}", clients=CLIENTS,
                seconds=SECONDS, read_gb=f"{rd['read_gb']:.1f}", read_seconds=f"{rd['read_seconds']:.1f}",
                **({"cache_resident_before": f"{before:.3f}", "cache_resident_after": f"{after:.3f}",
                    "cache_resident_later": f"{later:.3f}"} if cache else {}),
                **{f"{k}_{m}": f"{v[m]:.3f}" for k, v in res.items() for m in ("median", "p95", "p99", "p999", "max", "majflt_per_query")},
                **{f"{k}_{m}": f"{v[m]}" for k, v in res.items() for m in ("n", "over100")},
                **{f"{k}_qps": f"{v['qps']:.0f}" for k, v in res.items()}, build=os.environ.get("RUN_LABEL", ""))
    finally:
        c.execute("RESET ALL")
        c.execute(flip, (True, allidx))
        drop(files)


if __name__ == "__main__":
    main()
