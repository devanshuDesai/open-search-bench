"""Power cuts: a calipers index under writes, cut at random moments, then recovery checks.

The objection (round 16, JOURNAL P107 item 6): "calipers's cache and mask files live outside the WAL,
and every crash test kept the OS page cache. Show a power cut."

The cluster (Postgres 18.7 of $VECBENCH_PG with its pg_calipers; data checksums, fsync,
synchronous_commit and full_page_writes on) keeps its data directory on cutfs (lab/vec/cutfs.py), a
FUSE layer over ~/vecbench/cut/back that holds written data in memory until its file is synced. The
table holds CUT_ROWS rows of Cohere 1M as halfvec(768), with a calipers index. Each cycle:

  1. Two writers run transactions that insert BATCH new rows, delete BATCH and give BATCH/2 a new
     vector; each notes what a transaction did once its COMMIT returns. A maintainer runs VACUUM
     (which writes masks), calipers_fold, CHECKPOINT, ANALYZE and, now and then, REINDEX INDEX
     CONCURRENTLY. A reader searches at calipers.recall 0.9.
  2. After a random 2 to 20 s, every server process is killed with SIGKILL (the postmaster stopped
     first, so that it forks no more), and the layer cuts: every held page is dropped, or each kept
     with probability KEEP; in STRICT mode the layer also undoes the directory changes that no fsync
     of their directory made durable.
  3. The layer is mounted again with nothing held, and the server starts and recovers from the WAL.
  4. Checks: each row whose last committed change is known has it (present with the source row of
     its vector, or absent after a committed delete); no row exists that was never committed; 30
     queries by the index searching every list (calipers.recall = 1) give the same 10 distances as a
     sequential scan in one snapshot; calipers_verify finds the cache file sound and exact answers
     right; the server log after the restart has no PANIC and no ERROR.

Cycles rotate over (KEEP, STRICT) = (0, lenient), (0.5, lenient), (0, strict), (0.5, strict).
Then a control: fsync = off for CUT_CONTROL cycles, where a cut should lose committed rows or break
recovery. It shows that the layer drops what Postgres did not sync. The cluster is then removed.

Run it as CPU work (/root/vecbench/work.sh): it times nothing, but loads the machine.
Usage: VECBENCH_PG=/root/vecbench/pg-sb RUN_LABEL=<build> python -I lab/vec/powercut.py [CYCLES]
"""
import json, os, random, re, signal, subprocess, sys, threading, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

REPO = Path(__file__).resolve().parents[2]
PG = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-sb")).expanduser().resolve()
BIN = (PG / "18.7" / "bin").resolve()  # as the server's own command line names it
ROOT = Path(os.environ.get("CUT_ROOT", "~/vecbench/cut")).expanduser()
BACK, MNT, LOGS = ROOT / "back", ROOT / "mnt", ROOT / "logs"
DATA_B, DATA = BACK / "data", MNT / "data"
SERVER_LOG = LOGS / "server.log"
PORT = int(os.environ.get("CUT_PORT", "28935"))
ROWS = int(os.environ.get("CUT_ROWS", "20000"))
BATCH = int(os.environ.get("CUT_BATCH", "20"))
CONTROL = int(os.environ.get("CUT_CONTROL", "4"))
CYCLES = int(sys.argv[1]) if len(sys.argv) > 1 else 40
NQ = 30
AS = ["runuser", "-u", "vecbench", "--"]
MODES = [(0.0, False), (0.5, False), (0.0, True), (0.5, True)]
DSNAME = f"cohere-1m[:{ROWS}]/halfvec"
ds = Dataset("cohere-1m")
rng = random.Random(int(os.environ.get("CUT_SEED", "1")))


def pg(*args, check=True):
    r = subprocess.run(AS + [str(BIN / args[0]), *map(str, args[1:])], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed: {r.stdout}{r.stderr}")
    return r


def connect(autocommit=True, vector=True):
    c = psycopg.connect(f"host=127.0.0.1 port={PORT} user=bench dbname=postgres connect_timeout=10",
                        autocommit=autocommit, prepare_threshold=None)
    if vector:
        register_vector(c)
    return c


def hv(src):
    return HalfVector(ds.base[src])


# the layer

class Layer:
    def __init__(self, keep, strict, seed):
        self.report = LOGS / f"cut-{seed}.json"
        self.report.unlink(missing_ok=True)
        self.p = subprocess.Popen([sys.executable, "-I", str(REPO / "lab/vec/cutfs.py"), BACK, MNT, self.report,
                                   str(keep), "1" if strict else "0", str(seed)],
                                  stdin=subprocess.DEVNULL, stdout=open(LOGS / "cutfs.log", "a"), stderr=subprocess.STDOUT)
        for _ in range(200):
            if os.path.ismount(MNT):
                return
            if self.p.poll() is not None:
                sys.exit(f"cutfs exited with {self.p.returncode}; see {LOGS / 'cutfs.log'}")
            time.sleep(0.1)
        sys.exit("cutfs did not mount")

    def cut(self):
        fd = os.open(MNT / ".cutfs-ctl", os.O_WRONLY)
        try:
            os.write(fd, b"cut")
        finally:
            os.close(fd)

    def unmount(self):
        if subprocess.run(["umount", MNT], capture_output=True).returncode:
            subprocess.run(["umount", "-l", MNT], capture_output=True)
        self.p.wait(timeout=60)
        return json.loads(self.report.read_text()) if self.report.exists() else {}


# the server

def postmaster_pid():
    try:
        pid = int((DATA_B / "postmaster.pid").read_text().split()[0])
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace")
    except (OSError, ValueError, IndexError):
        return None
    return pid if str(BIN / "postgres") in cmd and str(DATA) in cmd else None


def kill_server():
    """SIGKILL to the postmaster and its children: the postmaster stopped first, so that it forks no
    more, then its children, then it. Returns how many processes died."""
    pid = postmaster_pid()
    if pid is None:
        return 0
    os.kill(pid, signal.SIGSTOP)
    kids = [int(x) for x in subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()]
    for k in kids + [pid]:
        try:
            os.kill(k, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for _ in range(300):
        if not any(alive(k) for k in kids + [pid]):
            break
        time.sleep(0.05)
    return len(kids) + 1


def alive(pid):
    """A process that exists and is not a zombie (the state follows the name, which may hold spaces)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def start_server():
    """Starts the server on the layer; a stale postmaster.pid whose number another process now has is
    removed first (a reboot would have cleared the process table)."""
    stale = 0
    try:
        pid = int((DATA_B / "postmaster.pid").read_text().split()[0])
        os.kill(pid, 0)
        (DATA_B / "postmaster.pid").unlink()
        stale = 1
    except (OSError, ValueError, IndexError):
        pass
    t = time.perf_counter()
    r = pg("pg_ctl", "-D", DATA, "-l", SERVER_LOG, "-w", "-t", "900", "start", check=False)
    return r.returncode == 0, round(time.perf_counter() - t, 1), stale


def log_since(offset):
    with open(SERVER_LOG, "rb") as f:
        f.seek(offset)
        return f.read().decode(errors="replace")


# what the writers know

class Known:
    """Each row's last committed change that a client saw confirmed: present (with its vector's source
    row) or deleted. A row touched by a transaction whose COMMIT got no answer is uncertain from then
    on and no longer checked."""
    def __init__(self):
        self.mu = threading.Lock()
        self.present = {i: i for i in range(ROWS)}  # id -> source row
        self.deleted, self.uncertain = set(), set()
        self.next_id = ROWS

    def take_ids(self, n):
        with self.mu:
            a = self.next_id
            self.next_id += n
            return list(range(a, a + n))


def writer(k, known, stop, counts):
    r = random.Random(rng.random())
    try:
        c = connect(autocommit=False)
    except psycopg.Error:
        return
    while not stop.is_set():
        with known.mu:
            live = [i for i in known.present if i % 2 == k]
        if len(live) < 3 * BATCH:
            break
        ins = known.take_ids(BATCH)
        dels = r.sample(live, BATCH)
        rest = list(set(live) - set(dels))
        ups = r.sample(rest, BATCH // 2)
        srcs_i = [r.randrange(ds.n) for _ in ins]
        srcs_u = [r.randrange(ds.n) for _ in ups]
        committing = False
        try:
            with c.cursor() as cur:
                cur.executemany("INSERT INTO t (id, src, embedding) VALUES (%s, %s, %s)",
                                [(i, s, hv(s)) for i, s in zip(ins, srcs_i)])
                cur.execute("DELETE FROM t WHERE id = ANY(%s)", (dels,))
                cur.executemany("UPDATE t SET src = %s, embedding = %s WHERE id = %s",
                                [(s, hv(s), i) for i, s in zip(ups, srcs_u)])
            committing = True
            c.commit()
        except psycopg.Error:
            if committing:  # COMMIT sent, no answer: it may or may not have committed
                with known.mu:
                    for i in ins + dels + ups:
                        known.present.pop(i, None)
                        known.deleted.discard(i)
                        known.uncertain.add(i)
            # (before COMMIT was sent nothing of the transaction can have committed)
            break
        with known.mu:
            for i, s in zip(ins, srcs_i):
                known.present[i] = s
            for i in dels:
                known.present.pop(i, None)
                known.deleted.add(i)
            for i, s in zip(ups, srcs_u):
                known.present[i] = s
        counts["txns"] += 1
        counts["rows"] += len(ins) + len(dels) + len(ups)
    try:
        c.close()
    except psycopg.Error:
        pass


def maintainer(stop, counts):
    r = random.Random(rng.random())
    try:
        c = connect()
    except psycopg.Error:
        return
    acts = [("vacuum", 0.35, "VACUUM t"), ("fold", 0.25, "SELECT calipers_fold('t_ix'::regclass)"),
            ("checkpoint", 0.15, "CHECKPOINT"), ("reindex", 0.08, "REINDEX INDEX CONCURRENTLY t_ix"),
            ("analyze", 0.07, "ANALYZE t"), ("pause", 0.10, None)]
    while not stop.is_set():
        name, _, sql = r.choices(acts, weights=[a[1] for a in acts])[0]
        try:
            if sql:
                c.execute(sql)
                counts[name] = counts.get(name, 0) + 1
        except psycopg.Error as e:
            if c.closed or c.broken:
                return
            counts["maint_errors"] = counts.get("maint_errors", 0) + 1
            counts["last_maint_error"] = str(e).splitlines()[0][:120]
        time.sleep(r.uniform(0.3, 1.5))


def reader(stop, counts):
    r = random.Random(rng.random())
    try:
        c = connect()
        c.execute("SET calipers.recall = 0.9")
    except psycopg.Error:
        return
    while not stop.is_set():
        try:
            c.execute("SELECT id FROM t ORDER BY embedding <=> %s LIMIT 10", (HalfVector(ds.queries[r.randrange(len(ds.queries))]),)).fetchall()
            counts["searches"] = counts.get("searches", 0) + 1
        except psycopg.Error:
            return


# checks

def check(known):
    out = {}
    with connect() as c:
        rows = dict(c.execute("SELECT id, src FROM t").fetchall())
        with known.mu:
            missing = [i for i, s in known.present.items() if i not in rows]
            wrong = [i for i, s in known.present.items() if i in rows and rows[i] != s]
            back = [i for i in known.deleted if i in rows]
            never = [i for i in rows if i not in known.present and i not in known.uncertain and i not in known.deleted]
            uncertain = len(known.uncertain)
        out.update(rows_now=len(rows), lost_committed=len(missing), wrong_src=len(wrong), resurrected=len(back),
                   never_committed=len(never), uncertain=uncertain)
        if missing or wrong or back or never:
            out["examples"] = dict(missing=missing[:5], wrong=wrong[:5], back=back[:5], never=never[:5])
        inv = [x for (x,) in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 't'::regclass AND NOT indisvalid")]
        out["invalid_indexes"] = len(inv)
        for x in inv:  # what a REINDEX CONCURRENTLY cut short leaves
            c.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {x}")
        qs = [HalfVector(ds.queries[i]) for i in rng.sample(range(len(ds.queries)), NQ)]
        sql = "SELECT embedding <=> %s FROM t ORDER BY embedding <=> %s LIMIT 10"
        with c.transaction():
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            c.execute("SET LOCAL calipers.recall = 1")
            lit = "'[" + ",".join(f"{x:.6f}" for x in qs[0].to_list()) + "]'::halfvec"
            plan = " ".join(r[0] for r in c.execute("EXPLAIN " + sql.replace("%s", lit)))
            a = [[round(d, 5) for (d,) in c.execute(sql, (q, q))] for q in qs]
            c.execute("SET LOCAL enable_indexscan = off")
            c.execute("SET LOCAL enable_bitmapscan = off")
            b = [[round(d, 5) for (d,) in c.execute(sql, (q, q))] for q in qs]
        out["index_plan"] = "t_ix" in plan
        out["differ"] = sum(x != y for x, y in zip(a, b))
        try:
            v = c.execute('SELECT "check", ok, detail FROM calipers_verify(\'t_ix\'::regclass, 30)').fetchall()
            out["verify"] = ";".join(f"{ch}={ok}" for ch, ok, _ in v)
            out["verify_ok"] = all(ok is not False for _, ok, _ in v)
            bad = [f"{ch}: {d}" for ch, ok, d in v if ok is False]
            if bad:
                out["verify_detail"] = " | ".join(bad)[:300]
        except psycopg.Error as e:
            out["verify"], out["verify_ok"] = f"error: {str(e).splitlines()[0][:150]}", False
    return out


def classify(lost):
    k = dict(wal=0, rel=0, cache=0, other=0)
    for path, n in lost.items():
        if "/pg_wal/" in path:
            k["wal"] += n
        elif "/pg_calipers/" in path:
            k["cache"] += n
        elif "/base/" in path or "/global/" in path:
            k["rel"] += n
        else:
            k["other"] += n
    return k


def scan_log(text):
    lines = text.splitlines()
    errs = [l for l in lines if re.search(r"\b(ERROR|PANIC|FATAL):", l)]
    fatal_ok = ("the database system is starting up", "the database system is in recovery mode",
                "the database system is not yet accepting connections", "consistent recovery state has not been yet reached",
                "terminating connection due to administrator command")
    bad = [l for l in errs if not any(s in l for s in fatal_ok)]
    calipers = [l for l in lines if "calipers:" in l]
    norm = lambda l: re.sub(r"\d+", "N", l.split("] ", 1)[-1])[:160]
    return dict(log_errors=len(bad), log_panics=sum("PANIC:" in l for l in lines),
                error_kinds=sorted({norm(l) for l in bad})[:6], calipers_log=len(calipers),
                calipers_kinds=sorted({norm(l) for l in calipers})[:8])


# the run

def setup():
    if os.path.ismount(MNT):
        kill_server()
        subprocess.run(["umount", "-l", MNT])
    subprocess.run(["rm", "-rf", "--", str(ROOT)], check=True)
    import pwd
    o = pwd.getpwnam("vecbench")
    for d in (ROOT, BACK, MNT, LOGS):
        d.mkdir(mode=0o700 if d != ROOT else 0o755)
        if d != ROOT:
            os.chown(d, o.pw_uid, o.pw_gid)
    os.chmod(MNT, 0o755)
    pg("initdb", "-D", DATA_B, "-U", "bench", "--data-checksums")  # on the backing disk: durable
    with open(DATA_B / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = '127.0.0.1'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = 128MB\n"
                "fsync = on\nsynchronous_commit = on\nfull_page_writes = on\nwal_level = replica\n"
                "max_wal_size = 256MB\nmin_wal_size = 80MB\ncheckpoint_timeout = 30s\nmax_connections = 30\njit = off\n"
                "shared_preload_libraries = 'pg_calipers'\ncalipers.preload = on\n"
                "autovacuum_naptime = 2s\nautovacuum_vacuum_scale_factor = 0.02\nautovacuum_vacuum_threshold = 200\n"
                "log_line_prefix = '%m [%p] %b '\nlog_min_messages = warning\n")


def load():
    with connect(vector=False) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_calipers")
    with connect() as c:
        c.execute(f"CREATE TABLE t (id bigint PRIMARY KEY, src int NOT NULL, embedding halfvec({ds.d}) NOT NULL)")
        with c.cursor().copy("COPY t (id, src, embedding) FROM STDIN") as cp:
            for i in range(ROWS):
                cp.write_row((i, i, hv(i)))
        c.execute("VACUUM ANALYZE t")
        c.execute("CREATE INDEX t_ix ON t USING calipers (embedding halfvec_cosine_ops)")
        c.execute("CHECKPOINT")


def cycle(n, known, keep, strict, fsync):
    stop, counts = threading.Event(), {"txns": 0, "rows": 0}
    threads = [threading.Thread(target=writer, args=(k, known, stop, counts)) for k in (0, 1)]
    threads += [threading.Thread(target=maintainer, args=(stop, counts)), threading.Thread(target=reader, args=(stop, counts))]
    for th in threads:
        th.start()
    run_s = round(rng.uniform(2, 20), 1)
    time.sleep(run_s)
    killed = kill_server()
    if not killed:
        sys.exit("the script found no server to kill: these cycles would test nothing")
    LAYER[0].cut()
    stop.set()
    for th in threads:
        th.join(timeout=60)
    rep = LAYER[0].unmount()
    LAYER[0] = Layer(*MODES[(n + 1) % len(MODES)], seed=n + 1)  # the next cycle's cut, mounted fresh
    offset = SERVER_LOG.stat().st_size
    ok, rec_s, stale = start_server()
    row = dict(cycle=n, keep=keep, strict=int(strict), fsync=fsync, run_s=run_s, killed=killed, txns=counts["txns"],
               rows_changed=counts["rows"], searches=counts.get("searches", 0),
               maint=",".join(f"{k}:{v}" for k, v in sorted(counts.items()) if k in ("vacuum", "fold", "checkpoint", "reindex", "analyze")),
               maint_errors=counts.get("maint_errors", 0),
               held_pages=rep.get("held_pages"), kept_pages=rep.get("kept_pages"), dropped_pages=rep.get("dropped_pages"),
               torn_files=rep.get("torn_files"), files_losing_pages=rep.get("files_losing_pages"),
               **{f"lost_{k}_pages": v for k, v in classify(rep.get("lost_pages_by_file", {})).items()},
               undone=rep.get("undone"), undo_errors=len(rep.get("undo_errors", [])), fsyncs=rep.get("fsyncs"),
               recovered=ok, recovery_s=rec_s, stale_pid=stale)
    if ok:
        try:
            row.update(check(known))
        except psycopg.Error as e:
            row["check_error"] = str(e).splitlines()[0][:200]
    row.update(scan_log(log_since(offset)))
    if counts.get("last_maint_error"):
        row["last_maint_error"] = counts["last_maint_error"]
    (LOGS / f"cut-{n}-report.json").write_text(json.dumps(rep, indent=1))
    log("powercut", DSNAME, **{k: v for k, v in row.items() if not isinstance(v, (dict, list))})
    print(json.dumps(row), flush=True)
    return row


LAYER = [None]


def main():
    setup()
    LAYER[0] = Layer(*MODES[0], seed=0)
    try:
        run()
    finally:  # (whatever happens: no server and no mount left behind)
        kill_server()
        if LAYER[0] is not None and os.path.ismount(MNT):
            try:
                LAYER[0].cut()
            except OSError:
                pass
            LAYER[0].unmount()


def run():
    ok, _, _ = start_server()
    if not ok:
        sys.exit("the first start failed: " + log_since(0)[-2000:])
    t = time.perf_counter()
    load()
    print(f"loaded {ROWS} rows and built the index in {time.perf_counter() - t:.1f} s", flush=True)
    known = Known()
    bad = 0
    total = CYCLES + CONTROL
    for n in range(total):
        fsync = "off" if n >= CYCLES else "on"
        if n == CYCLES:
            with connect() as c:
                c.execute("ALTER SYSTEM SET fsync = off")
                c.execute("SELECT pg_reload_conf()")
        keep, strict = MODES[n % len(MODES)]
        row = cycle(n, known, keep, strict, fsync)
        failed = (not row["recovered"] or row.get("check_error") or row.get("lost_committed") or row.get("wrong_src")
                  or row.get("resurrected") or row.get("never_committed") or row.get("differ") or not row.get("verify_ok", False)
                  or row.get("log_panics") or row.get("log_errors"))
        if failed and fsync == "on":
            bad += 1
            print(f"cycle {n} FAILED; the server log is in {SERVER_LOG}", flush=True)
            break
        if not row["recovered"]:
            break
    kill_server()
    LAYER[0].cut()
    LAYER[0].unmount()
    LAYER[0] = None
    if not bad and not os.environ.get("CUT_KEEP_FILES"):
        subprocess.run(["rm", "-rf", "--", str(BACK)], check=True)
    print("failed cycles:", bad, flush=True)


if __name__ == "__main__":
    main()
