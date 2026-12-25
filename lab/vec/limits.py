"""A full disk and a memory limit: what each engine does when its volume fills, and how much memory
its build needs.

The objections: an index that writes a whole new cache at each fold needs room on the disk for a
second one, and may stop writes or vacuum when the disk is nearly full; and its build may need a
large machine.

disk (python -I lab/vec/limits.py disk [engine ...]): for each engine, a fresh cluster whose data
directory is on a tmpfs of DISK_MB (its WAL on the real disk, as a separate WAL volume often is), and
a table of ROWS rows of Cohere 1M. A file on the volume (the filler) sets the room left. Steps:
  build-full   CREATE INDEX with BUILD_ROOM_MB left: the error, and whether the server, the table and
               the volume's room are as before (no file left behind);
  build        CREATE INDEX with the filler gone: its time, and the most room it took while it ran
               (read every 50 ms): the room a build needs;
  inserts      the filler set so that ROOM_MB stay free, and set again after each batch of BATCH
               rows, so the table can always grow: INSERTS rows, a batch a transaction. A fold that
               writes a new cache needs more room than that. Counted: the batches that failed and
               their first error, the folds, the unfolded rows; then 20 exact queries (calipers.recall
               = 1) against a sequential scan;
  vacuum       DELETE of DELETES rows, then VACUUM, still with ROOM_MB free: its error, if any; then
               VACUUM (INDEX_CLEANUP OFF);
  autovacuum   AV_ROUNDS rounds, still with ROOM_MB free: DELETE of DELETES other rows, then autovacuum
               turned on for the table (naptime 5 s, threshold 1,000 rows) for up to AV_WAIT_S
               seconds, until it has run and left no dead rows. Counted: its runs, the dead rows
               left, the errors in the server's log, the masks (calipers), the exact queries;
  room again   the filler gone: a batch of inserts, the folds waited for, VACUUM, and the exact
               queries again.

memory (python -I lab/vec/limits.py memory [engine ...]): writes.py's cluster (its table base,
WRITES_BASE rows) started inside a memory cgroup of each of LIMITS MiB (0: none), with
shared_buffers SB; CREATE INDEX for each engine; read every 100 ms, the cgroup's resident memory
(rss: anonymous pages, what cannot be written out to make room) and all it holds (usage: with the
page cache it can drop); its failcnt (times it reached the limit and had to reclaim), OOM kills,
the build's time, and the recall of 100 queries at one setting, against the exact top 10. The
machine has no swap.
"""
import os, subprocess, sys, threading, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import writes as W
import reembed as R
import grow as G
from common import log
from pgvector import HalfVector
from pgvector.psycopg import register_vector
import psycopg
import re
from collections import Counter

ds = W.Dataset(W.DS)
VOL = Path(os.environ.get("LIMITS_VOL", "~/vecbench/limits-vol")).expanduser()
WAL = Path(os.environ.get("LIMITS_WAL", "~/vecbench/limits-wal")).expanduser()
PGLOG = Path(os.environ.get("LIMITS_LOG", "~/vecbench/limits-pg.log")).expanduser()
DATA = VOL / "data"
FILLER = VOL / "filler"
PORT = int(os.environ.get("LIMITS_PORT", "28981"))
DISK_MB = int(os.environ.get("DISK_MB", "1100"))
ROWS = int(os.environ.get("ROWS", "200000"))
BUILD_ROOM_MB = int(os.environ.get("BUILD_ROOM_MB", "150"))
ROOM_MB = int(os.environ.get("ROOM_MB", "60"))
BATCH = int(os.environ.get("BATCH", "1000"))
INSERTS = int(os.environ.get("INSERTS", "100000"))
DELETES = int(os.environ.get("DELETES", "5000"))
AV_ROUNDS = int(os.environ.get("AV_ROUNDS", "3"))
AV_WAIT_S = float(os.environ.get("AV_WAIT_S", "120"))
LIMITS = [int(x) for x in os.environ.get("LIMITS", "0,2048,1024,512,384").split(",")]
SB = os.environ.get("SB", "128MB")
NQ = 100
CG = Path("/sys/fs/cgroup/memory/vecbench_limits")
SQL = "SELECT id FROM g ORDER BY embedding <=> %s LIMIT 10"
USING = {
    "calipers": "calipers (embedding halfvec_cosine_ops)",
    "vchordrq": W.ENGINES["vchordrq"][0],
    # VectorChord's build samples sampling_factor x lists rows for k-means (256 x 2,000 by default:
    # about 1.5 GB at 768 d), whatever maintenance_work_mem says; a smaller sample for small machines.
    "vchordrq_small": W.ENGINES["vchordrq"][0].replace("[build.internal]\n", "[build.internal]\nsampling_factor = 32\n"),
    "hnsw": W.ENGINES["hnsw"][0],
}
SEARCH = {"calipers": ["SET calipers.recall = 0.95"], "vchordrq": W.ENGINES["vchordrq"][2], "vchordrq_small": W.ENGINES["vchordrq"][2],
          "hnsw": W.ENGINES["hnsw"][2]}
# (every list, so the answer is exact or nearly: calipers.recall = 1 is exact)
EXACT = {"calipers": ["SET calipers.recall = 1"], "vchordrq": ["SET vchordrq.probes = '2000'", "SET vchordrq.epsilon = 4"]}


# ---- disk -------------------------------------------------------------------------------------

def free_mb():
    s = os.statvfs(VOL)
    return s.f_bavail * s.f_frsize / 2**20


def fill(room_mb):
    """Sets the filler's length so that room_mb stay free on the volume (0 removes it)."""
    have = FILLER.stat().st_size if FILLER.exists() else 0
    want = max(0, int(have + (free_mb() - room_mb) * 2**20)) if room_mb else 0
    if want == 0:
        FILLER.unlink(missing_ok=True)
        return
    if want < have:
        os.truncate(FILLER, want)
    elif want > have:
        fd = os.open(FILLER, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.posix_fallocate(fd, 0, want)
        finally:
            os.close(fd)


def dconnect():
    c = psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=True, prepare_threshold=None)
    try:
        register_vector(c)
    except psycopg.ProgrammingError:
        pass  # (before CREATE EXTENSION vector)
    return c


def mount():
    if os.path.ismount(VOL):
        subprocess.run(["umount", VOL], check=True)
    VOL.mkdir(parents=True, exist_ok=True)
    subprocess.run(["mount", "-t", "tmpfs", "-o", f"size={DISK_MB}m,mode=0700,uid=996,gid=995", "tmpfs", VOL], check=True)
    if WAL.exists():
        subprocess.run(["rm", "-rf", "--", str(WAL)], check=True)
    WAL.mkdir(mode=0o700)
    os.chown(WAL, 996, 995)
    W.pg("initdb", "-D", DATA, "-U", "bench", "--data-checksums", "--waldir", WAL)
    with open(DATA / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = 128MB\n"
                "maintenance_work_mem = 512MB\nmax_parallel_maintenance_workers = 3\nwal_level = replica\nmax_wal_size = 1GB\n"
                "jit = off\nmax_connections = 20\nmax_worker_processes = 16\nshared_preload_libraries = 'vchord'\n"
                "calipers.replaced_cache_keep = 0\nlog_autovacuum_min_duration = 0\n")
    PGLOG.touch()
    os.chown(PGLOG, 996, 995)
    PGLOG.write_text("")
    W.pg("pg_ctl", "-D", DATA, "-l", PGLOG, "-w", "start")


def unmount():
    W.pg("pg_ctl", "-D", DATA, "-m", "fast", "-w", "stop", check=False)
    subprocess.run(["umount", VOL], check=False)
    subprocess.run(["rm", "-rf", "--", str(WAL)], check=False)


def copy_rows(c, lo, hi, ids_from=None):
    d = ds.d
    row = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", d)])
    with c.cursor().copy("COPY g (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
        copy.write(b"PGCOPY\n\xff\r\n\x00" + bytes(8))
        for s in range(lo, hi, 50_000):
            x = ds.base[s:min(s + 50_000, hi)]
            buf = np.empty(len(x), dtype=row)
            buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(s, s + len(x)), 4 + 2 * d, d, 0, x
            copy.write(buf.tobytes())
        copy.write(b"\xff\xff")


def leftovers(c):
    """Files in the cache directory and in pgsql_tmp: (cache files, temporary files)."""
    caches = sorted(p.name for p in (DATA / "pg_calipers").rglob("*") if p.is_file()) if (DATA / "pg_calipers").exists() else []
    tmp = sorted(p.name for p in DATA.rglob("pgsql_tmp*") if p.is_file())
    return len(caches), len(tmp)


def exact(c, engine):
    """Of 20 queries, how many differ between the index searching every list and a sequential scan."""
    if engine not in EXACT:
        return ""
    cur = c.cursor(binary=True)
    diff = 0
    for v in ds.queries[:20]:
        c.execute("RESET ALL")
        c.execute("SET enable_seqscan = off")
        for s in EXACT[engine]:
            c.execute(s)
        a = [r[0] for r in cur.execute(SQL, (HalfVector(v),)).fetchall()]
        # (the settings stay: VectorChord's planner needs its probes set even for a plan without its index)
        c.execute("SET enable_seqscan = on")
        c.execute("SET enable_indexscan = off")
        c.execute("SET enable_bitmapscan = off")
        b = [r[0] for r in cur.execute(SQL, (HalfVector(v),)).fetchall()]
        diff += a != b
    c.execute("RESET ALL")
    return diff


def info(c, engine):
    if engine != "calipers":
        return dict(index_mb=c.execute("SELECT pg_relation_size('g_ix') >> 20").fetchone()[0])
    fold, delta, folded = c.execute("SELECT fold, delta_bytes, folded FROM calipers_index_info('g_ix'::regclass)").fetchone()
    return dict(fold=fold, unfolded_mb=(delta - folded) >> 20, index_mb=c.execute("SELECT pg_relation_size('g_ix') >> 20").fetchone()[0])


def log_count(text):
    return PGLOG.read_text(errors="replace").count(text)


def err(e):
    return str(e).splitlines()[0][:160].replace("\t", " ") if e else ""


def disk(engine):
    mount()
    try:
        c = dconnect()
        for ext in ("vector", "pg_calipers", "vchord"):
            c.execute(f"CREATE EXTENSION IF NOT EXISTS {ext} CASCADE")
        c.close()
        c = dconnect()
        c.execute(f"CREATE TABLE g (id int, embedding halfvec({ds.d})) WITH (autovacuum_enabled = off)")
        copy_rows(c, 0, ROWS)
        c.execute("VACUUM ANALYZE g")
        base = dict(engine=engine, build=W.LABEL, rows=ROWS, disk_mb=DISK_MB)
        table_mb = c.execute("SELECT pg_total_relation_size('g') >> 20").fetchone()[0]

        # build-full
        fill(BUILD_ROOM_MB)
        before = free_mb()
        t, e = time.perf_counter(), None
        try:
            c.execute(f"CREATE INDEX g_ix ON g USING {USING[engine]}")
        except psycopg.Error as x:
            e = x
        s = time.perf_counter() - t
        c = dconnect() if c.closed or c.broken else c
        caches, tmps = leftovers(c)
        log("limits", W.DS, step="build-full", **base, room_mb=BUILD_ROOM_MB, ok=e is None, s=f"{s:.1f}", error=err(e),
            alive=c.execute("SELECT count(*) FROM g").fetchone()[0] == ROWS, free_before_mb=f"{before:.0f}", free_after_mb=f"{free_mb():.0f}",
            cache_files=caches, tmp_files=tmps)
        if e is None:
            c.execute("DROP INDEX g_ix")

        # build
        fill(0)
        before, low, done = free_mb(), [free_mb()], threading.Event()

        def watch():
            while not done.is_set():
                low.append(free_mb())
                time.sleep(0.05)
        th = threading.Thread(target=watch)
        th.start()
        t = time.perf_counter()
        c.execute(f"CREATE INDEX g_ix ON g USING {USING[engine]}")
        s = time.perf_counter() - t
        done.set()
        th.join()
        log("limits", W.DS, step="build", **base, s=f"{s:.1f}", table_mb=table_mb, took_mb=f"{before - min(low):.0f}",
            kept_mb=f"{before - free_mb():.0f}", exact_differ=exact(c, engine), **info(c, engine))

        # inserts with ROOM_MB free
        fill(ROOM_MB)
        failed, why, folds0, nospace0 = 0, Counter(), info(c, engine).get("fold"), log_count("No space left")
        t = time.perf_counter()
        for lo in range(ROWS, ROWS + INSERTS, BATCH):
            try:
                with c.transaction():
                    copy_rows(c, lo, lo + BATCH)
            except psycopg.Error as x:
                failed += 1
                why[re.sub(r'[0-9a-f]{6,}|\d+', 'N', err(x))[:70]] += 1
            fill(ROOM_MB)
        s = time.perf_counter() - t
        if engine == "calipers":
            time.sleep(5)
        log("limits", W.DS, step="inserts", **base, room_mb=ROOM_MB, batches=INSERTS // BATCH, failed=failed, errors="; ".join(f"{n}x {m}" for m, n in why.most_common(3)),
            s=f"{s:.1f}", rows_now=c.execute("SELECT count(*) FROM g").fetchone()[0], folds=(info(c, engine).get("fold") or 0) - (folds0 or 0),
            nospace_logged=log_count("No space left") - nospace0, exact_differ=exact(c, engine), **info(c, engine))

        # vacuum with ROOM_MB free
        c.execute("DELETE FROM g WHERE id %% 40 = 0 AND id < %s", (DELETES * 40,))
        fill(ROOM_MB)
        e = None
        t = time.perf_counter()
        try:
            c.execute("VACUUM g")
        except psycopg.Error as x:
            e = x
        s = time.perf_counter() - t
        e2 = None
        if e is not None:
            try:
                c.execute("VACUUM (INDEX_CLEANUP OFF) g")
            except psycopg.Error as x:
                e2 = x
        log("limits", W.DS, step="vacuum", **base, room_mb=ROOM_MB, ok=e is None, s=f"{s:.1f}", error=err(e),
            index_cleanup_off_ok=(e2 is None) if e is not None else "", error2=err(e2),
            dead=c.execute("SELECT n_dead_tup FROM pg_stat_user_tables WHERE relname = 'g'").fetchone()[0],
            exact_differ=exact(c, engine), **info(c, engine))

        # autovacuum with ROOM_MB free: AV_ROUNDS rounds of DELETES deletes, each left to autovacuum
        c.execute("ALTER SYSTEM SET autovacuum_naptime = '5s'")
        c.execute("SELECT pg_reload_conf()")
        for r in range(AV_ROUNDS):
            c.execute("DELETE FROM g WHERE id %% 40 = %s AND id < %s", (1 + r, DELETES * 40))
            fill(ROOM_MB)
            av0 = c.execute("SELECT autovacuum_count FROM pg_stat_user_tables WHERE relname = 'g'").fetchone()[0]
            at = len(PGLOG.read_bytes())
            c.execute("ALTER TABLE g SET (autovacuum_enabled = on, autovacuum_vacuum_threshold = 1000, autovacuum_vacuum_scale_factor = 0)")
            t = time.perf_counter()
            while time.perf_counter() - t < AV_WAIT_S:
                time.sleep(1)
                av, dead = c.execute("SELECT autovacuum_count, n_dead_tup FROM pg_stat_user_tables WHERE relname = 'g'").fetchone()
                if av > av0 and dead == 0:
                    break
            s = time.perf_counter() - t
            c.execute("ALTER TABLE g SET (autovacuum_enabled = off)")
            new = PGLOG.read_bytes()[at:].decode(errors="replace").splitlines()
            errors = [ln.split("ERROR:", 1)[1].strip() for ln in new if "ERROR:" in ln]
            log("limits", W.DS, step="autovacuum", **base, round=r + 1, room_mb=ROOM_MB, free_mb=f"{free_mb():.0f}",
                waited_s=f"{s:.0f}", autovacuums=av - av0, dead=dead, ok=av > av0 and dead == 0 and not errors,
                errors=len(errors), error=errors[0][:160].replace("\t", " ") if errors else "",
                masks=len(list((DATA / "pg_calipers").rglob("*.mask"))) if (DATA / "pg_calipers").exists() else 0,
                exact_differ=exact(c, engine), **info(c, engine))
        c.execute("ALTER SYSTEM RESET autovacuum_naptime")
        c.execute("SELECT pg_reload_conf()")

        # room again
        fill(0)
        if engine == "calipers":
            time.sleep(61)  # (a fold worker that failed is not started again for a minute)
        with c.transaction():
            copy_rows(c, ROWS + INSERTS, ROWS + INSERTS + BATCH)
        if engine == "calipers":
            G.wait_for_folds(c)
        e = None
        try:
            c.execute("VACUUM g")
        except psycopg.Error as x:
            e = x
        if engine == "calipers":
            G.wait_for_folds(c)
        log("limits", W.DS, step="room again", **base, vacuum_ok=e is None, error=err(e), free_mb=f"{free_mb():.0f}",
            exact_differ=exact(c, engine), **info(c, engine))
        c.close()
    finally:
        unmount()


# ---- memory -----------------------------------------------------------------------------------

def cg(name, value=None):
    p = CG / name
    if value is not None:
        p.write_text(str(value))
        return None
    return p.read_text()


def stat():
    s = dict(line.split() for line in cg("memory.stat").splitlines())
    return int(s["total_rss"]), int(cg("memory.usage_in_bytes"))


def start_in_cgroup(limit_mib, mwm):
    CG.mkdir(exist_ok=True)
    cg("memory.limit_in_bytes", f"{limit_mib}M" if limit_mib else -1)
    cg("memory.max_usage_in_bytes", 0)
    cg("memory.failcnt", 0)
    cmd = W.AS + [str(W.BIN / "pg_ctl"), "-D", str(W.DIR), "-l", str(W.DIR / "log"), "-w", "-o",
                  f"-c shared_buffers={SB} -c maintenance_work_mem={mwm}", "start"]
    subprocess.run(["sh", "-c", f'echo $$ > {CG}/cgroup.procs && exec "$@"', "sh", *cmd], check=True, capture_output=True)


def stop():
    W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "-w", "stop", check=False)


def ooms():
    for line in cg("memory.oom_control").splitlines():
        if line.startswith("oom_kill "):
            return int(line.split()[1])
    return -1


def memory(engines):
    stop()
    # The truth below is taken from the first WRITES_BASE rows: the table must hold those and no more
    # (churn.py's runs leave base at 1,000,000 rows).
    start_in_cgroup(0, "1GB")
    with W.connect() as c:
        n, top = c.execute("SELECT count(*), max(id) + 1 FROM base").fetchone()
    stop()
    assert n == top == W.BASE, f"base holds {n} rows (ids to {top}); set WRITES_BASE={n}"
    q = ds.queries[:NQ].astype(np.float16).astype(np.float32)
    x = ds.base[:W.BASE].astype(np.float16).astype(np.float32)
    gt = R.top10(q, x)
    del x
    sql = "SELECT id FROM base ORDER BY embedding <=> %s LIMIT 10"
    try:
        for limit in LIMITS:
            for engine in engines:
                mwm = "1GB" if not limit else f"{max(64, min(1024, limit // 2))}MB"
                start_in_cgroup(limit, mwm)
                oom0 = ooms()
                peak, done = [stat()], threading.Event()

                def watch():
                    while not done.is_set():
                        try:
                            peak.append(stat())
                        except OSError:
                            pass
                        time.sleep(0.1)
                th = threading.Thread(target=watch)
                th.start()
                e, rec = None, ""
                t = time.perf_counter()
                try:
                    with W.connect() as c:
                        c.execute("DROP INDEX IF EXISTS lim_ix")
                        c.execute("SET statement_timeout = '45min'")
                        c.execute(f"CREATE INDEX lim_ix ON base USING {USING[engine]}")
                        s = time.perf_counter() - t
                        c.execute("RESET statement_timeout")
                        for st in SEARCH[engine]:
                            c.execute(st)
                        cur = c.cursor(binary=True)
                        found = [[r[0] for r in cur.execute(sql, (HalfVector(v),)).fetchall()] for v in ds.queries[:NQ]]
                        rec = f"{np.mean([len(set(f) & set(g)) / 10 for f, g in zip(found, gt)]):.4f}"
                        c.execute("DROP INDEX lim_ix")
                except psycopg.Error as x:
                    e, s = x, time.perf_counter() - t
                done.set()
                th.join()
                log("limits", W.DS, step="memory", engine=engine, build=W.LABEL, rows=W.BASE, limit_mib=limit, shared_buffers=SB,
                    maintenance_work_mem=mwm, ok=e is None, s=f"{s:.1f}", error=err(e), recall=rec, setting=";".join(SEARCH[engine]),
                    peak_rss_mb=max(p[0] for p in peak) >> 20, peak_usage_mb=int(cg("memory.max_usage_in_bytes")) >> 20,
                    failcnt=cg("memory.failcnt").strip(), oom_kills=ooms() - oom0)
                if e is not None:
                    # A fast shutdown sent while the postmaster begins its crash recovery left it in
                    # "stopping" with no startup process (Postgres 18.7): wait until it serves again.
                    cg("memory.limit_in_bytes", -1)
                    for _ in range(120):
                        try:
                            with W.connect():
                                break
                        except psycopg.Error:
                            time.sleep(0.5)
                stop()
                if e is not None:
                    # (a backend killed by the OOM killer: the server restarted itself; the index may be left invalid)
                    start_in_cgroup(0, "1GB")
                    with W.connect() as c:
                        c.execute("DROP INDEX IF EXISTS lim_ix")
                    stop()
    finally:
        stop()
        try:
            CG.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    what, engines = sys.argv[1], sys.argv[2:] or ["calipers", "vchordrq"]
    if what == "disk":
        for engine in engines:
            disk(engine)
    else:
        memory(engines)
