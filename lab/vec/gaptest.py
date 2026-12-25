"""How long vector queries run as full scans after a failover, a restore or the automatic REINDEX.

A reviewer wrote: "After a failover, a restore, pg_upgrade or your own automatic REINDEX, vector
queries become full scans for minutes." This script runs the test the reviewer asked for. Each
argument is one variant:

- default: pg_calipers's defaults.
- preload: calipers.preload = on on both nodes.
- wait30: calipers.rebuild_wait = '30s' on both nodes.
- codes_in_pages: the index is made WITH (codes_in_pages = true), so its codes reach the standby
  by WAL.
- restore_nocache: calipers.cache_in_backups = off on the primary. A base backup is taken after the
  automatic REINDEX. The primary is stopped, and the backup is started as the new primary.
- steady: no REINDEX (calipers.reindex_growth = 0). The standby has only replayed the inserts and
  their folds when it is promoted: a failover in normal running, with a standby that served no
  queries.
- steady_preload: steady with calipers.preload = on on both nodes.
- steady_hnsw: steady with a pgvector HNSW index (m 16, ef_construction 64, ef_search 40, the
  defaults) in place of calipers's, for comparison.
pg_upgrade is not tested.

Each variant starts from nothing. A primary loads the first half of the rows (250,000 of Cohere
1M as halfvec(768)) and builds a calipers index (halfvec_cosine_ops). An async hot standby is made
from it with pg_basebackup and streams through a slot. (restore_nocache makes no standby: nothing
would use it.) The primary then inserts the other half (rows 250,000 to 499,999) in COPYs of
10,000 rows and folds the index (calipers_fold), so the worker's growth check sees every row.
calipers.reindex_growth is 2: pg_calipers's default is 4, which would not rebuild an index at twice
its build's rows. The script waits for "rebuilt it with REINDEX CONCURRENTLY" in the primary's
log, and for the standby to replay the primary's WAL up to that point. The standby has no
readers until then. Then the primary is stopped (fast) and the standby promoted.

At once, clients query the new primary: 100 queries a second, open-loop. A dispatcher hands
each query to a free client when it is due, whether or not earlier queries have returned. There
are 100 clients, each on its own connection with statement_timeout = 500ms. Queries that end
within about 0.5 s keep about 50 of them busy, so a free client is always there. Each query is
  SELECT id FROM t ORDER BY embedding <=> $1::halfvec LIMIT 10
with the next of Cohere 1M's 1,000 query vectors. The clients connect after the promotion, as
an application would after a failover. The load runs 300 s, or until 60 s after the first index
scan, whichever comes first.

A sampler reads the index's idx_scan in pg_stat_user_indexes every 0.25 s. The first index scan
is the first sample above the count read just after the promotion. A backend reports its counts
when its statement ends, at most once a second, so this time can be up to about a second late.
In wait30, a scan that waits for the cache and then times out counts as an index scan too: there
cache_ready_s, slow_seconds and last_timeout_s say more.

Recorded per variant: seconds from the promotion (or the restored node's start) to the first
index scan; the rebuild's start and end on the new primary, from its log (negative: before the
promotion); p50 and p99 latency and timeouts in the window before the first index scan and in the
window after it (a query belongs to the window it was due in); queries due, sent, completed,
timed out, failed, and sent more than 0.1 s late; seconds with a timeout or a p99 over 50 ms.
Latency is from the time a query was due to its answer or its timeout error. A query that
waited for a free client counts that wait, and a timeout counts with its time.

One row per variant goes to log.tsv as a gap row (VECBENCH_LOG moves it).

Servers: the Postgres of VECBENCH_PG (/root/vecbench/pg-sb), run as the OS user vecbench, on
127.0.0.1 ports 28950-28952 only, with no Unix socket, and data under /root/vecbench/gap. All are
stopped and removed at the end, on an error too. A full variant needs about 5 GB of disk at its
peak (two copies of an 820 MB table, caches, the REINDEX's temporary file, WAL); the script does
not start a variant with less free than GAP_ROWS x 10 kB.

GAP_WRITES (0): rows a second inserted into the new primary from the promotion until the queries stop, in
COPYs of 100, from row GAP_ROWS on, so that the new primary folds while its cache is still folded forward (red
team round 20, objection 4). Logged: the rows inserted, the COPYs' p50 and p99, their errors, and the folds.

Knobs, for a smoke test: GAP_ROWS (500000; half built, half inserted), GAP_RATE (100 a second),
GAP_SECONDS (300), GAP_AFTER (60), GAP_CLIENTS (as many as the rate, at least 8), GAP_TIMEOUT
(500ms), GAP_LABEL (the build field; else RUN_LABEL, else the md5 of pg_calipers.so).

Usage, as root:
  .venv/bin/python -I lab/vec/gaptest.py default preload wait30 codes_in_pages restore_nocache
"""
import os, queue, re, shutil, signal, socket, subprocess, sys, threading, time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np
import psycopg

from common import Dataset, log
import multinode as mn
import ops

PGROOT = Path(os.environ.get("VECBENCH_PG", "/root/vecbench/pg-sb")).resolve()
BIN = PGROOT / "18.7" / "bin"
DIR = Path("/root/vecbench/gap")
P, S, R = (DIR / "primary", 28950), (DIR / "standby", 28951), (DIR / "restored", 28952)
PORTS = range(28950, 28960)
assert all(n[1] in PORTS for n in (P, S, R))
T, IDX = "t", "t_embedding_idx"
ROWS = int(os.environ.get("GAP_ROWS", "500000"))
FIRST = ROWS // 2
RATE = float(os.environ.get("GAP_RATE", "100"))
SECONDS = float(os.environ.get("GAP_SECONDS", "300"))
AFTER = float(os.environ.get("GAP_AFTER", "60"))
CLIENTS = int(os.environ.get("GAP_CLIENTS", str(max(8, round(RATE)))))
TIMEOUT = os.environ.get("GAP_TIMEOUT", "500ms")
WRITES = float(os.environ.get("GAP_WRITES", "0"))
VARIANTS = ("default", "preload", "wait30", "codes_in_pages", "restore_nocache", "steady", "steady_preload", "steady_hnsw")
SQL = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
REBUILT = re.compile(r"rebuilt it with REINDEX CONCURRENTLY in ([\d.]+) s")
NOT_REBUILT = re.compile(r"calipers: .*(: not rebuilt|stopped \(|is tried again in|was not rebuilt)|\bPANIC\b")
STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}) UTC ")
LABEL = ""


def say(*a):
    mn.say(*a)


def pg(*args, check=True):
    return ops.pg(*args, check=check, bin=BIN)


def ci(node):
    return mn.ci(node[1], app="gap")


def conf(port, variant):
    extra = {"preload": "calipers.preload = on\n", "wait30": "calipers.rebuild_wait = '30s'\n",
             "restore_nocache": "calipers.cache_in_backups = off\n", "steady_preload": "calipers.preload = on\n"}.get(variant, "")
    if variant.startswith("steady"):
        extra += "calipers.reindex_growth = 0\n"  # (after the line that sets 2: the last one counts)
    return (f"listen_addresses = '127.0.0.1'\nunix_socket_directories = ''\nport = {port}\nshared_buffers = 256MB\n"
            f"maintenance_work_mem = 1GB\nmax_connections = {CLIENTS + 30}\njit = off\nwal_level = replica\n"
            "max_wal_senders = 4\nmax_replication_slots = 4\nmax_wal_size = 256MB\nmin_wal_size = 64MB\n"
            "max_slot_wal_keep_size = 4GB\nhot_standby = on\nhot_standby_feedback = on\nmax_worker_processes = 16\n"
            "shared_preload_libraries = 'pg_calipers'\ncalipers.reindex_growth = 2\n"
            "log_line_prefix = '%m [%p] %b '\nlog_timezone = 'UTC'\nlog_min_error_statement = panic\n" + extra)


def start(node):
    ops.start(node, bin=BIN)


def stop(node, mode="fast"):
    if (node[0] / "postmaster.pid").exists():
        pg("pg_ctl", "-D", node[0], "-m", mode, "-w", "-t", "60", "stop", check=False)
        if (node[0] / "postmaster.pid").exists() and mode != "immediate":
            pg("pg_ctl", "-D", node[0], "-m", "immediate", "-w", "-t", "60", "stop", check=False)


def clean():
    """Stops this script's servers (only those under DIR) and removes DIR."""
    for node in (R, S, P):
        stop(node)
    shutil.rmtree(DIR, ignore_errors=True)


def log_text(node):
    p = node[0] / "server.log"
    return p.read_text(errors="replace") if p.exists() else ""


def stamp(line):
    m = STAMP.match(line)
    return datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp() if m else None


def issues(text):
    """Log lines that would worry an operator, less the queries' own timeouts."""
    return [l for l in mn.interesting(text.splitlines()) if "statement timeout" not in l]


def wait_folds(c, limit_s=600):
    t, quiet = time.time(), 0.0
    while quiet < 2.0 and time.time() - t < limit_s:
        busy = c.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'calipers fold'").fetchone()[0]
        quiet = 0.0 if busy else quiet + 0.5
        time.sleep(0.5)


def wait_rebuilt(node, since, limit_s=1800):
    """Seconds the automatic REINDEX took, from its log line; exits if the worker gave up or failed."""
    t = time.time()
    while time.time() - t < limit_s:
        text = log_text(node)[since:]
        m = REBUILT.search(text)
        if m:
            return float(m[1])
        bad = [l for l in text.splitlines() if NOT_REBUILT.search(l)]
        if bad:
            sys.exit(f"the automatic REINDEX failed: {bad[0][:300]}")
        time.sleep(1)
    sys.exit(f"no automatic REINDEX within {limit_s} s")


def idx_scans(c):
    return c.execute("SELECT coalesce(sum(idx_scan), 0) FROM pg_stat_user_indexes WHERE relname = %s AND indexrelname = %s", (T, IDX)).fetchone()[0]


class Load:
    """Open-loop queries: a dispatcher puts each query in a queue when it is due; CLIENTS threads, each with a connection
    of its own, take them. A query taken after stop_at is not sent (counted as unsent)."""

    def __init__(self, conninfo, lits, t_start, stop_at):
        self.conninfo, self.lits, self.t_start, self.stop_at = conninfo, lits, t_start, stop_at
        self.q = queue.SimpleQueue()
        self.rows = []  # (due, sent, end, kind)
        self.due = self.unsent = self.connect_failures = 0
        self.errors = {}
        self.lock = threading.Lock()
        self.clients = [threading.Thread(target=self.client, daemon=True) for _ in range(CLIENTS)]
        self.dispatcher = threading.Thread(target=self.dispatch, daemon=True)

    def start(self):
        for th in self.clients + [self.dispatcher]:
            th.start()

    def note(self, e):
        msg = re.sub(r"\s+", " ", str(e)).strip()[:120] or type(e).__name__
        with self.lock:
            self.errors[msg] = self.errors.get(msg, 0) + 1

    def dispatch(self):
        i = 0
        while True:
            due = self.t_start + i / RATE
            if due >= self.stop_at:
                break
            wait = due - time.time()
            if wait > 0:
                time.sleep(min(wait, 0.05))
                continue
            self.q.put((i, due))
            i += 1
        self.due = i
        for _ in self.clients:
            self.q.put(None)

    def connect(self):
        while time.time() < self.stop_at:
            try:
                c = psycopg.connect(self.conninfo, autocommit=True, prepare_threshold=None)
                c.execute(f"SET statement_timeout = '{TIMEOUT}'")
                return c
            except psycopg.Error as e:
                with self.lock:
                    self.connect_failures += 1
                self.note(e)
                time.sleep(0.2)
        return None

    def client(self):
        c = self.connect()
        while True:
            item = self.q.get()
            if item is None:
                break
            i, due = item
            sent = time.time()
            if sent >= self.stop_at or c is None:
                with self.lock:
                    self.unsent += 1
                continue
            try:
                c.execute(SQL, (self.lits[i % len(self.lits)],)).fetchall()
                kind = "ok"
            except psycopg.errors.QueryCanceled:
                kind = "timeout"
            except psycopg.Error as e:
                kind = "error"
                self.note(e)
                if c.broken or c.closed:
                    c = self.connect()
            self.rows.append((due, sent, time.time(), kind))
        if c is not None:
            c.close()

    def finish(self):
        self.dispatcher.join(timeout=30)
        for th in self.clients:
            th.join(timeout=30)

    def abort(self):
        self.stop_at = 0.0


def ms(x):
    return f"{x * 1e3:.1f}"


def window(rows):
    """(queries, p50 ms, p99 ms, timeouts) of rows (due, sent, end, kind); latency from due to answer or timeout."""
    lat = np.array([e - d for d, s, e, k in rows if k in ("ok", "timeout")])
    tos = sum(k == "timeout" for *_, k in rows)
    if not len(lat):
        return len(rows), "-", "-", tos
    return len(rows), ms(np.percentile(lat, 50)), ms(np.percentile(lat, 99)), tos


def per_second(rows, t0):
    by = {}
    for d, s, e, k in rows:
        by.setdefault(int((d - t0) // 1), []).append((e - d, k))
    return by


def lsn_after_rebuild(variant, ds, f):
    """Phase 1: the primary (and the standby), the first rows and the build, the inserts, the automatic REINDEX.
    Returns the rebuilt index's oid and the primary's WAL position after it."""
    pg("initdb", "-D", P[0], "-U", "bench", "--no-sync", "--data-checksums")
    with open(P[0] / "postgresql.conf", "a") as fh:
        fh.write(conf(P[1], variant))
    start(P)
    with mn.connect(ci(P)) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
        f["growth_default"] = c.execute("SELECT boot_val FROM pg_settings WHERE name = 'calipers.reindex_growth'").fetchone()[0]
        c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding halfvec({ds.d}))")
        c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
        t0 = time.time()
        ops.copy_rows(c, np.arange(FIRST, dtype=np.int32), np.asarray(ds.base[:FIRST]), table=T, half=True)
        f["copy_s"] = f"{time.time() - t0:.1f}"
        opts = " WITH (codes_in_pages = true)" if variant == "codes_in_pages" else ""
        am = "hnsw" if variant == "steady_hnsw" else "calipers"
        t0 = time.time()
        c.execute(f"CREATE INDEX {IDX} ON {T} USING {am} (embedding halfvec_cosine_ops){opts}")
        f["build_s"] = f"{time.time() - t0:.1f}"
        c.execute(f"VACUUM ANALYZE {T}")
        c.execute("CHECKPOINT")
    say(f"[{variant}] primary: {FIRST} rows, index built in {f['build_s']} s")
    if variant != "restore_nocache":
        pg("pg_basebackup", "-h", "127.0.0.1", "-p", P[1], "-U", "bench", "-D", S[0], "-X", "stream", "-c", "fast",
           "-R", "-C", "-S", "gap_standby")
        mn.auto_conf(S, f"port = {S[1]}\n")
        start(S)
        say(f"[{variant}] standby streaming")
    since = len(log_text(P))
    batch = max(1_000, min(10_000, (ROWS - FIRST) // 10))
    t0 = time.time()
    with mn.connect(ci(P)) as c:
        for s in range(FIRST, ROWS, batch):
            e = min(ROWS, s + batch)
            ops.copy_rows(c, np.arange(s, e, dtype=np.int32), np.asarray(ds.base[s:e]), table=T, half=True)
        f["insert_s"] = f"{time.time() - t0:.1f}"
        if am == "calipers":
            wait_folds(c)
            c.execute(f"SELECT calipers_fold('{IDX}'::regclass)")
    if variant.startswith("steady"):
        f["reindex_s"] = "-"
        say(f"[{variant}] inserted rows {FIRST} to {ROWS - 1} in {f['insert_s']} s; no REINDEX")
    else:
        say(f"[{variant}] inserted rows {FIRST} to {ROWS - 1} in {f['insert_s']} s; waiting for the automatic REINDEX")
        t0 = time.time()
        f["reindex_s"] = f"{wait_rebuilt(P, since):.1f}"
        say(f"[{variant}] automatic REINDEX done ({f['reindex_s']} s by its log line; waited {time.time() - t0:.1f} s)")
    with mn.connect(ci(P)) as c:
        m = ops.info(c, IDX) if am == "calipers" else {"format": "-", "built_rows": FIRST, "fold": "-"}
        oid = c.execute(f"SELECT '{IDX}'::regclass::oid").fetchone()[0]
        lsn = ops.lsn_int(c.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0])
    f["format"], f["index_rows"], f["fold"] = m["format"], m["built_rows"], m["fold"]
    return oid, lsn


def post_writer(ds, node, t0, stop, out):
    """Inserts rows ROWS.. into the promoted node at WRITES rows a second, in COPYs of 100, until stop()."""
    lat, errors, i, k = [], [], ROWS, 0
    with mn.connect(ci(node)) as c:
        while not stop() and i + 100 <= ds.n:
            due = t0 + k * 100 / WRITES
            if due > time.time():
                time.sleep(min(due - time.time(), 0.05))
                continue
            s0 = time.time()
            try:
                ops.copy_rows(c, np.arange(i, i + 100, dtype=np.int32), np.asarray(ds.base[i:i + 100]), table=T, half=True)
                lat.append(time.time() - s0)
                i += 100
            except psycopg.Error as e:
                errors.append(str(e).splitlines()[0][:120])
                time.sleep(0.2)
            k += 1
    out.update(inserted=i - ROWS, lat=lat, errors=errors, seconds=time.time() - t0)


def run(variant, ds, lits):
    f = {}
    oid, lsn = lsn_after_rebuild(variant, ds, f)
    if variant == "restore_nocache":
        t0 = time.time()
        pg("pg_basebackup", "-h", "127.0.0.1", "-p", P[1], "-U", "bench", "-D", R[0], "-X", "stream", "-c", "fast")
        f["backup_s"] = f"{time.time() - t0:.1f}"
        files = ops.cache_files(R[0])
        f["backup_cache_files"], f["backup_cache_mb"] = len(files), round(sum(x[1] for x in files))
        mn.auto_conf(R, f"port = {R[1]}\n")
        node, verb = R, "start"
    else:
        replay = mn.wait_replay(ci(S), lsn)
        if replay is None:
            sys.exit("the standby did not replay the primary's WAL within 600 s")
        f["replay_wait_s"] = f"{replay:.1f}"
        node, verb = S, "promote"
    plog = log_text(P)
    stop(P)
    shutil.rmtree(P[0], ignore_errors=True)  # (the old primary is not used again: its disk goes back now)
    t0 = time.time()
    if verb == "promote":
        pg("pg_ctl", "-D", S[0], "-w", "-t", "120", "promote")
    else:
        start(R)
    t_prom = time.time()
    f[f"{verb}_s"] = f"{t_prom - t0:.2f}"
    mon = mn.connect(ci(node))
    base = idx_scans(mon)
    t_load = time.time()
    load = Load(ci(node), lits, t_load, t_prom + SECONDS)
    load.start()
    pw, pwt, fold0 = {}, None, None
    if WRITES > 0 and verb == "promote":
        with mn.connect(ci(node)) as c:
            fold0 = ops.info(c, IDX)["fold"] if variant != "steady_hnsw" else None
        pwt = threading.Thread(target=post_writer, args=(ds, node, t_prom, lambda: time.time() >= load.stop_at, pw), daemon=True)
        pwt.start()
    f["load_start_ms"] = ms(t_load - t_prom)
    first, tick, samples, slow_samples = None, t_load, 0, 0
    try:
        while time.time() < load.stop_at:
            tick += 0.25
            if tick > time.time():
                time.sleep(max(0.0, tick - time.time()))
            else:
                tick = time.time()  # (a slow sample: no burst to catch up)
            t_ask = time.time()
            try:
                mon = mon if mon is not None and not mon.closed else mn.connect(ci(node))
                v = idx_scans(mon)
            except psycopg.Error:
                if mon is not None:
                    mon.close()
                mon = None
                continue
            samples += 1
            slow_samples += time.time() - t_ask > 0.25
            if first is None and v > base:
                first = time.time()
                load.stop_at = min(load.stop_at, first + AFTER)
                say(f"[{variant}] first index scan {first - t_prom:.2f} s after the {verb}")
    finally:
        if load.stop_at > time.time():
            load.abort()
        load.finish()
        if mon is not None:
            mon.close()
    if pwt is not None:
        pwt.join(timeout=60)
        lat = np.array(pw.get("lat") or [0.0])
        fold1 = None
        if fold0 is not None:
            with mn.connect(ci(node)) as c:
                fold1 = ops.info(c, IDX)["fold"]
        f.update(post_writes_asked=f"{WRITES:g}", post_inserted=pw.get("inserted", 0),
                 post_writes_reached=f"{pw.get('inserted', 0) / max(pw.get('seconds', 1.0), 1e-9):.0f}",
                 post_copy_p50_ms=ms(np.percentile(lat, 50)), post_copy_p99_ms=ms(np.percentile(lat, 99)),
                 post_write_errors=len(pw.get("errors", [])), post_folds=(fold1 - fold0) if fold0 is not None else "-")
        say(f"[{variant}] writes on the new primary: {f['post_inserted']} rows ({f['post_writes_reached']} a second of {WRITES:g}), "
            f"COPY p50 {f['post_copy_p50_ms']} ms, p99 {f['post_copy_p99_ms']} ms, {f['post_write_errors']} errors "
            f"{pw.get('errors', [])[:1]}; folds {f['post_folds']}")
    t_end = time.time()
    text = log_text(node)
    stop(node)
    rows = sorted(load.rows)
    split = first if first is not None else float("inf")
    before = [r for r in rows if r[0] < split]
    after = [r for r in rows if r[0] >= split]
    b, a = window(before), window(after)
    by = per_second(rows, t_prom)
    slow = sorted(s for s, v in by.items()
                  if any(k != "ok" for _, k in v) or np.percentile([x for x, k in v if k in ("ok", "timeout")] or [0.0], 99) > 0.05)
    tos = [r[0] - t_prom for r in rows if r[3] == "timeout"]
    # the new primary's rebuild of the cache, from its log (format 5 only; format 4 makes it from the pages)
    making = [stamp(l) for l in text.splitlines() if f"making the cache of index {oid} again from the table" in l]
    made = [(stamp(l), float(m[1])) for l in text.splitlines() for m in [re.search(rf"made the cache of index {oid} again from the table in ([\d.]+) s", l)] if m]
    f.update(first_index_scan_s=f"{first - t_prom:.2f}" if first is not None else "none",
             rebuild_start_s=f"{making[0] - t_prom:.1f}" if making and making[0] else "-",
             cache_ready_s=f"{made[0][0] - t_prom:.1f}" if made and made[0][0] else "-",
             rebuild_s=f"{made[0][1]:.1f}" if made else "-",
             due=load.due, sent=len(rows), completed=sum(r[3] == "ok" for r in rows), timeouts=len(tos),
             errors=sum(r[3] == "error" for r in rows), unsent=load.unsent, late_sends=sum(r[1] - r[0] > 0.1 for r in rows),
             before_queries=b[0], before_p50_ms=b[1], before_p99_ms=b[2], before_timeouts=b[3],
             after_queries=a[0], after_p50_ms=a[1], after_p99_ms=a[2], after_timeouts=a[3],
             slow_seconds=len(slow), last_timeout_s=f"{max(tos):.1f}" if tos else "-", run_s=f"{t_end - t_prom:.1f}",
             idx_samples=samples, idx_samples_over_250ms=slow_samples, connect_failures=load.connect_failures,
             log_issues=len(issues(text)) + len(issues(plog)))
    # a short account
    say(f"[{variant}] {ROWS} rows ({FIRST} built, then {ROWS - FIRST} inserted); format {f['format']}; fold {f['fold']}; "
        f"automatic REINDEX {f['reindex_s']} s; {verb} {f[f'{verb}_s']} s")
    say(f"[{variant}] first index scan {f['first_index_scan_s']} s after the {verb}; cache rebuild from the table: start "
        f"{f['rebuild_start_s']} s, ready {f['cache_ready_s']} s, took {f['rebuild_s']} s")
    say(f"[{variant}] before it: {b[0]} queries, p50 {b[1]} ms, p99 {b[2]} ms, {b[3]} timeouts; "
        f"after it: {a[0]} queries, p50 {a[1]} ms, p99 {a[2]} ms, {a[3]} timeouts")
    say(f"[{variant}] due {f['due']}, sent {f['sent']}, completed {f['completed']}, timeouts {f['timeouts']}, errors {f['errors']}, "
        f"unsent {f['unsent']}, sent late {f['late_sends']}; {len(slow)} seconds with a timeout or p99 over 50 ms; last timeout "
        f"{f['last_timeout_s']} s")
    if load.errors:
        say(f"[{variant}] client errors: " + "; ".join(f"{k} x{v}" for k, v in sorted(load.errors.items(), key=lambda x: -x[1])[:5]))
    print("   s  sent    ok  timeout  error  p50_ms  p99_ms", flush=True)
    for s0 in range(0, max(by) + 1 if by else 0, 5):
        v = [x for s in range(s0, s0 + 5) for x in by.get(s, [])]
        lat = [x for x, k in v if k in ("ok", "timeout")]
        p = (ms(np.percentile(lat, 50)), ms(np.percentile(lat, 99))) if lat else ("-", "-")
        print(f"{s0:4d} {len(v):5d} {sum(k == 'ok' for _, k in v):5d} {sum(k == 'timeout' for _, k in v):8d} "
              f"{sum(k == 'error' for _, k in v):6d} {p[0]:>7} {p[1]:>7}", flush=True)
    lines = [l for l in text.splitlines() if "calipers:" in l]
    for l in lines[-8:]:
        print(f"  {node[0].name} log: {l[:240]}", flush=True)
    for l in (issues(plog) + issues(text))[:8]:
        print(f"  log issue: {l[:240]}", flush=True)
    return f


def port_free(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) != 0


def on_term(*_):
    raise KeyboardInterrupt


def main():
    global LABEL
    if os.geteuid() != 0:
        sys.exit("run as root (the servers run as vecbench through runuser)")
    if not (BIN / "postgres").exists():
        sys.exit(f"no Postgres at {BIN}")
    variants = sys.argv[1:] or list(VARIANTS)
    if [v for v in variants if v not in VARIANTS]:
        sys.exit(f"usage: gaptest.py [{' | '.join(VARIANTS)}] ...")
    lib = Path(subprocess.run([str(BIN / "pg_config"), "--pkglibdir"], capture_output=True, text=True).stdout.strip()) / "pg_calipers.so"
    md5 = subprocess.run(["md5sum", str(lib)], capture_output=True, text=True).stdout[:8]
    LABEL = os.environ.get("GAP_LABEL") or os.environ.get("RUN_LABEL") or f"pg_calipers library {md5}"
    ds = Dataset("cohere-1m")
    if ROWS > ds.n or FIRST < 1_000:
        sys.exit(f"GAP_ROWS must be 2,000 to {ds.n}")
    lits = ["[" + ",".join(f"{x:.6g}" for x in q) + "]" for q in ds.queries]
    dataset = f"cohere-1m-{ROWS // 1000}k"
    say(f"{PGROOT}: {LABEL}; {ROWS} rows, {RATE:g} queries a second from {CLIENTS} clients, timeout {TIMEOUT}, "
        f"at most {SECONDS:g} s or {AFTER:g} s after the first index scan; variants {' '.join(variants)}")
    signal.signal(signal.SIGTERM, on_term)
    try:
        for v in variants:
            clean()
            busy = [p for p in (P[1], S[1], R[1]) if not port_free(p)]
            need = ROWS * 10_000
            free = shutil.disk_usage(DIR.parent).free
            try:
                if busy:
                    sys.exit(f"ports {busy} are in use by something else")
                if free < need:
                    sys.exit(f"{free >> 20} MB free under {DIR.parent}, under the {need >> 20} MB a run of {ROWS} rows may take")
                DIR.mkdir(parents=True)
                ops.own(DIR)
                f = run(v, ds, lits)
                log("gap", dataset, engine="hnsw" if v == "steady_hnsw" else "calipers", build=LABEL, variant=v, rows=ROWS, built=FIRST, rate=f"{RATE:g}",
                    clients=CLIENTS, timeout=TIMEOUT, **f)
            except (SystemExit, Exception) as e:
                msg = re.sub(r"\s+", " ", str(e.code if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}")).strip()[:300]
                say(f"[{v}] failed: {msg}")
                log("gap", dataset, engine="hnsw" if v == "steady_hnsw" else "calipers", build=LABEL, variant=v, rows=ROWS, built=FIRST, rate=f"{RATE:g}",
                    clients=CLIENTS, timeout=TIMEOUT, error=msg)
            finally:
                clean()
    finally:
        clean()


if __name__ == "__main__":
    main()
