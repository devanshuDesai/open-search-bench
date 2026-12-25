"""How a query's time at a fixed recall grows past 1M rows, on one data set: calipers against pgvector's HNSW
(red-team round 15, objection 1: "past 1M rows you are an IVF index: your cost grows like the square root of
the rows, and a graph's like their logarithm").

scaling.py measured both engines in memory from 125,000 to 1M rows of Cohere 1M. This script goes past 1M on
the 10M table of pg10m.py (`items`, Cohere 10M as halfvec(768), loaded in id order). For N rows it builds a
partial index on the first N rows (`WHERE id < N`); the queries carry the same predicate, so the planner can
use it. One index at a time (the disk holds one):

  calipers       its default lists (one per 64 rows)
  calipers_sqrt  4 x sqrt(N) lists (the setting REPORT's 10M table used: 12,649 at 10M)
  hnsw         pgvector, m 16, ef_construction 200 (scaling.py's). At 4M its index (about 8 GB) does not fit
               the disk, so it runs at 1M and 2M only.

The truth for N is the exact 10 nearest of the first N rows by their halfvec values: calipers's exact search
(calipers.probes = 0) on the first calipers index built for N, checked against a sequential scan on 5 queries,
and saved (data/vec/cohere-10m/gt-<N>.i32), so later engines reuse it. A calipers build spools its rows at 2
bytes a value (6 GB at 4M), more than the disk has free, so calipers builds spool to a tablespace on /dev/shm
(temp_tablespaces); the spool goes when the build ends, and the tablespace when the script ends.

For each index: the other indexes on `items` are marked invalid for the run (as pg10m.py does), the index and
the table's blocks that hold the first N rows are prewarmed (the table into the OS cache, `read`; the heap is
not in id order, so the blocks are found by sampling, see heap_range), and each setting's plan is
checked. One client; per setting, 200 queries once untimed and three timed passes, the middle pass logged.
Settings: calipers.recall 0.85 to 0.995 (scaling.py's); HNSW ef_search 20 to 1,000.

    VECBENCH_PG=/root/vecbench/pg-sb python -I lab/vec/scale10m.py calipers:1000000 calipers_sqrt:1000000 hnsw:1000000

With CALIBRATE=500, a calipers index is calibrated (calipers_calibrate) on 500 queries other than the 200 timed ones
before its sweep, and logged as engine calipers_cal or calipers_sqrt_cal.
"""
import os, subprocess, sys, threading, time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, log
import pg10m
from pg10m import connect, start, stop, used_mb

NQ = 200
CALIBRATE = int(os.environ.get("CALIBRATE", "0"))  # >0: calipers_calibrate on that many other queries before the sweep
SHM = Path("/dev/shm/scale10m_tmp")
SETTINGS = {
    "calipers": [f"calipers.recall={r}" for r in (0.85, 0.9, 0.95, 0.97, 0.98, 0.99, 0.995)],
    "hnsw": [f"hnsw.ef_search={e}" for e in (20, 40, 80, 160, 320, 640, 1000)],
}


def using(engine, n):
    if engine == "calipers":
        return "calipers (embedding halfvec_cosine_ops)", None
    if engine == "calipers_sqrt":
        lists = round(4 * n ** 0.5)
        return f"calipers (embedding halfvec_cosine_ops) WITH (lists = {lists})", lists
    if engine == "hnsw":
        return "hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 200)", None
    sys.exit(f"unknown engine {engine}")


def tablespace(c):
    """A tablespace on /dev/shm for calipers's build spool."""
    if not c.execute("SELECT 1 FROM pg_tablespace WHERE spcname = 'shmtmp'").fetchone():
        SHM.mkdir(exist_ok=True)
        subprocess.run(["chown", "vecbench:vecbench", str(SHM)], check=True)
        c.execute(f"CREATE TABLESPACE shmtmp LOCATION '{SHM}'")


def drop_tablespace(c):
    if c.execute("SELECT 1 FROM pg_tablespace WHERE spcname = 'shmtmp'").fetchone():
        c.execute("DROP TABLESPACE shmtmp")
    subprocess.run(["rm", "-rf", str(SHM)], check=False)


def cache_mb():
    """The size of calipers's cache files (pg_calipers/ in the data directory), in MB."""
    d = pg10m.DIR / "pg_calipers"  # (a directory a database)
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) >> 20 if d.exists() else 0


def build(c, engine, n):
    name = f"sc10_{engine}_{n}"
    sql, lists = using(engine, n)
    if c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (name,)).fetchone():
        return name, lists, None
    c.execute("SET max_parallel_maintenance_workers = 3")
    if engine == "hnsw":
        c.execute("SET maintenance_work_mem = '6GB'")  # the graph of 2M halfvec rows needs about 4.2 GB
    else:
        tablespace(c)
        c.execute("SET temp_tablespaces = shmtmp")
    peak, base, done = [0], used_mb(), threading.Event()

    def sample():
        while not done.wait(5):
            peak[0] = max(peak[0], used_mb() - base)
    th = threading.Thread(target=sample, daemon=True)
    th.start()
    t0 = time.perf_counter()
    c.execute(f"CREATE INDEX {name} ON items USING {sql} WHERE id < {n}")
    seconds = time.perf_counter() - t0
    done.set()
    th.join()
    c.execute("RESET maintenance_work_mem")
    c.execute("RESET temp_tablespaces")
    c.execute("RESET max_parallel_maintenance_workers")
    pages = c.execute("SELECT pg_relation_size(%s::regclass)", (name,)).fetchone()[0] >> 20
    log("scale10m_build", f"cohere-10m[:{n}]/halfvec", engine=engine, rows=n, lists=lists or "default", seconds=f"{seconds:.1f}",
        index_mb=pages, cache_mb=cache_mb() if engine != "hnsw" else 0, machine_mb_above_idle_peak=peak[0])
    return name, lists, seconds


def text(q):
    return "[" + ",".join(f"{x:.6g}" for x in q) + "]"


MAP_MAX = 4_000_000


def id_map(c):
    """The ctid (block, offset) of every row with id < MAP_MAX: one sequential pass over the table (15.6 GB, about
    10 minutes here), kept in a file. With it the truth check reads every row with id < n, not only the block range
    that holds most of them: 1.0% of the rows with id < 1M and 1.5% of those < 2M lie outside that range."""
    p = ROOT / pg10m.DS / f"ctid-lt-{MAP_MAX}.npy"
    if p.exists():
        return np.load(p)
    out, count = np.full((MAP_MAX, 2), -1, dtype=np.int64), 0
    t0 = time.time()
    with c.transaction():
        c.execute("SET LOCAL enable_indexscan = off")
        c.execute("SET LOCAL enable_bitmapscan = off")
        cur = c.cursor(name="idmap")
        cur.itersize = 100_000
        cur.execute(f"SELECT id, ctid::text FROM items WHERE id < {MAP_MAX}")
        while rows := cur.fetchmany(100_000):
            for i, t in rows:
                b, o = t[1:-1].split(",")
                out[i] = (int(b), int(o))
            count += len(rows)
        cur.close()
    assert count == MAP_MAX and (out[:, 0] >= 0).all(), (count, int((out[:, 0] < 0).sum()))
    np.save(p, out)
    print(f"id map: {count} rows with id < {MAP_MAX} in {time.time() - t0:.0f} s", flush=True)
    return out


def truth(c, n, texts, name, span, where, force=False):
    """The exact 10 nearest of the first n rows (halfvec values): calipers's exact search, checked on 5 queries at once
    against every row with id < n: a TID range scan of the blocks that hold most of them (`span`, from heap_range),
    and a TID scan of the others, whose ctids `where` (id_map) gives. (A sequential scan reads 15.6 GB at about
    25 MB/s here.) `force`: check again where the answers are on file, and replace them."""
    p = ROOT / pg10m.DS / f"gt-{n}.i32"
    if p.exists() and not force:
        return np.fromfile(p, dtype=np.int32).reshape(-1, 10)
    sql = f"SELECT id, embedding <=> %s::halfvec FROM items WHERE id < {n} ORDER BY embedding <=> %s::halfvec LIMIT 10"
    c.execute("SET calipers.probes = 0")
    plan = " ".join(r[0] for r in c.execute("EXPLAIN " + sql, (texts[0], texts[0])).fetchall())
    assert name in plan, plan
    gt, dist = np.empty((len(texts), 10), dtype=np.int32), []
    for i, t in enumerate(texts):
        rows = c.execute(sql, (t, t)).fetchall()
        assert len(rows) == 10, (i, len(rows))
        gt[i] = [r[0] for r in rows]
        dist.append([r[1] for r in rows])
    c.execute("RESET calipers.probes")
    k = 5
    cols = ", ".join(f"embedding <=> %s::halfvec" for _ in range(k))
    scan = f"SELECT id, {cols} FROM items WHERE ctid >= %s::tid AND ctid < %s::tid AND id < {n}"
    best = [np.full(10, np.inf) for _ in range(k)]
    with c.transaction():
        c.execute("SET LOCAL enable_indexscan = off")
        c.execute("SET LOCAL enable_bitmapscan = off")
        cur = c.cursor(name="check")
        cur.itersize = 50_000
        cur.execute(scan, (*texts[:k], f"({span[0]},0)", f"({span[1] + 1},0)"))
        seen = 0
        while rows := cur.fetchmany(50_000):
            seen += len(rows)
            d = np.array([r[1:] for r in rows], dtype=np.float64)
            for i in range(k):
                best[i] = np.sort(np.concatenate([best[i], np.partition(d[:, i], min(9, len(d) - 1))[:10]]))[:10]
        cur.close()
        # the rows outside the span, by their ctids
        m = where[:n]
        out = m[(m[:, 0] < span[0]) | (m[:, 0] > span[1])]
        tids = [f"({b},{o})" for b, o in out]
        scan2 = f"SELECT id, {cols} FROM items WHERE ctid = ANY(%s::tid[]) AND id < {n}"
        outside = 0
        for i0 in range(0, len(tids), 5000):
            rows = c.execute(scan2, (*texts[:k], tids[i0:i0 + 5000])).fetchall()
            outside += len(rows)
            if rows:
                d = np.array([r[1:] for r in rows], dtype=np.float64)
                for i in range(k):
                    best[i] = np.sort(np.concatenate([best[i], np.partition(d[:, i], min(9, len(d) - 1))[:10]]))[:10]
        seen += outside
    bad = sum(not np.allclose(dist[i], best[i], rtol=0, atol=1e-6) for i in range(k))
    log("scale10m_truth", f"cohere-10m[:{n}]/halfvec", rows=n, queries=len(texts), checked=k, mismatched=bad, rows_scanned=seen,
        outside_span=outside)
    for i in range(k):
        if not np.allclose(dist[i], best[i], rtol=0, atol=1e-6):
            print(f"query {i}: calipers {np.round(dist[i], 6).tolist()}\n         scan   {np.round(best[i], 6).tolist()}", flush=True)
    assert seen == n, f"the check read {seen} of the {n} rows"
    assert bad == 0, "calipers's exact search differs from a scan of the table"
    if p.exists() and not np.array_equal(np.fromfile(p, dtype=np.int32).reshape(-1, 10), gt):
        print(f"note: the answers on file for {n} differ from these (ties?): replaced", flush=True)
    gt.tofile(p)
    return gt


def heap_range(c, n, blocks, step=5000):
    """The table's blocks that hold the rows with id < n: (first, last, share of sampled blocks that hold some).
    The heap is not in id order (pg10m's HNSW build in steps re-inserted the rows, the highest ids first), so the
    smallest id of every step-th block is read by its ctids (a TID range scan reads one block) and the range runs
    from a step before the first block with one to a step past the last."""
    hits, seen = [], 0
    for b in range(0, blocks, step):
        lo = c.execute("SELECT min(id) FROM items WHERE ctid >= %s::tid AND ctid < %s::tid", (f"({b},0)", f"({b + 1},0)")).fetchone()[0]
        seen += 1
        if lo is not None and lo < n:
            hits.append(b)
    if not hits:
        return 0, blocks - 1, 0.0
    return max(0, hits[0] - step), min(blocks - 1, hits[-1] + step), len(hits) / seen


def run(c, engine, n, name, lists, seconds, texts, gt):  # (the table's blocks for n prewarmed by main)
    kind = "hnsw" if engine == "hnsw" else "calipers"  # (calipers, calipers_sqrt, and either with _cal)
    allidx = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'items'::regclass").fetchall()]
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    sql = f"SELECT id FROM items WHERE id < {n} ORDER BY embedding <=> %s::halfvec LIMIT 10"
    c.execute(flip, (False, [x for x in allidx if x != name]))
    try:
        c.execute(f"SELECT {'calipers_prewarm' if kind == 'calipers' else 'pg_prewarm'}(%s::regclass)", (name,))
        size = c.execute("SELECT pg_relation_size(%s::regclass)", (name,)).fetchone()[0] >> 20
        for setting in SETTINGS[kind]:
            k, v = setting.split("=")
            c.execute(f"SET {k} = {v}")
            plan = " ".join(r[0] for r in c.execute("EXPLAIN " + sql, (texts[0],)).fetchall())
            assert name in plan, plan
            found, passes = 0, []
            for p in range(4):
                ms = np.empty(len(texts))
                for i, t in enumerate(texts):
                    t0 = time.perf_counter()
                    ids = [r[0] for r in c.execute(sql, (t,)).fetchall()]
                    ms[i] = (time.perf_counter() - t0) * 1e3
                    if p == 0:
                        found += len(set(ids) & set(gt[i].tolist()))
                if p:
                    passes.append(ms)
            passes.sort(key=np.median)
            ms = passes[1]
            c.execute(f"RESET {k}")
            log("scale10m", f"cohere-10m[:{n}]/halfvec", engine=engine, setting=setting, rows=n, lists=lists or "default",
                recall=f"{found / (len(texts) * 10):.4f}", ms_median=f"{np.median(ms):.3f}", ms_p95=f"{np.percentile(ms, 95):.3f}",
                pass_medians="/".join(f"{np.median(x):.2f}" for x in passes), index_mb=size,
                build_s=f"{seconds:.1f}" if seconds else "-")
    finally:
        c.execute(flip, (True, allidx))


def main():
    steps = [(e, int(n)) for e, n in (s.split(":") for s in sys.argv[1:])]
    Q, _ = pg10m.queries()
    texts = [text(q) for q in Q[:NQ]]
    start()
    try:
        with connect() as c:
            c.execute("SET max_parallel_workers_per_gather = 0")
            c.execute("SET statement_timeout = '3h'")
            # the cluster's catalog may hold an older pg_calipers than the library's (pg10m was made with pg-bench's)
            have, want = c.execute("SELECT extversion, default_version FROM pg_extension JOIN pg_available_extensions ON name = extname "
                                   "WHERE extname = 'pg_calipers'").fetchone()
            if have != want:
                c.execute("ALTER EXTENSION pg_calipers UPDATE")
                print(f"pg_calipers {have} -> {want}", flush=True)
            blocks = c.execute("SELECT pg_relation_size('items') / current_setting('block_size')::int").fetchone()[0]
            where = id_map(c)
            only = bool(os.environ.get("TRUTH_ONLY"))  # build, check calipers's exact answers again, drop: no sweep
            spans = {}
            for engine, n in steps:
                name, lists, seconds = build(c, engine, n)
                try:
                    # the table's blocks that hold the rows with id < n, into the OS cache
                    if n not in spans:
                        spans[n] = heap_range(c, n, blocks)
                        first, last, share = spans[n]
                        print(f"rows < {n}: table blocks {first} to {last} of {blocks} ({(last - first + 1) / blocks:.1%}; "
                              f"{share:.1%} of sampled blocks hold some)", flush=True)
                    c.execute("SELECT pg_prewarm('items', 'read', 'main', %s, %s)", spans[n][:2])
                    gt = truth(c, n, texts, name, spans[n], where, force=only) if engine != "hnsw" else np.fromfile(ROOT / pg10m.DS / f"gt-{n}.i32", dtype=np.int32).reshape(-1, 10)
                    if not only and engine != "hnsw" and CALIBRATE:
                        # calipers_calibrate on queries other than the timed ones (Q[NQ:NQ+CALIBRATE]), then the sweep
                        cal = "{" + ",".join(f'"{text(q)}"' for q in Q[NQ:NQ + CALIBRATE]) + "}"
                        t0 = time.perf_counter()
                        rows = c.execute("SELECT lists, recall FROM calipers_calibrate(%s::regclass, %s::halfvec[], 10)", (name, cal)).fetchall()
                        print(f"calibrated {name} on {CALIBRATE} queries in {time.perf_counter() - t0:.1f} s: "
                              + " ".join(f"{l}:{float(r):.4f}" for l, r in rows), flush=True)
                        run(c, engine + "_cal", n, name, lists, seconds, texts, gt)
                    elif not only:
                        run(c, engine, n, name, lists, seconds, texts, gt)
                finally:
                    if not os.environ.get("KEEP"):
                        c.execute(f"DROP INDEX IF EXISTS {name}")
            drop_tablespace(c)
    finally:
        stop()


if __name__ == "__main__":
    main()
