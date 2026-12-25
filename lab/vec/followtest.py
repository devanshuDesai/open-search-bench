"""A standby that serves queries while its primary takes steady inserts: how long its queries stall at each fold.

A reviewer wrote: "A standby's cache stays at its last fold. After each fold it replays, every scan waits for a
full rewrite of the cache (7 GB at 10M rows). Read replicas stall after every fold, not only after a failover."
This script measures that.

Each argument is one variant:
- calipers: pg_calipers's defaults (calipers.reindex_growth = 0, so no automatic REINDEX runs during the test).
- calipers_preload: the same with calipers.preload = on on both nodes.
- hnsw: a pgvector HNSW index (m 16, ef_construction 64, ef_search 40) in place of calipers's, for comparison.
- calipers_large: calipers with calipers.view_rows_max = 0 on the standby: its scans never make a view's mask themselves,
  as on an index over 2 million rows; only the worker does, before it folds forward (red team round 20, B1).
- calipers_recall: calipers with calipers.recall = 0.95 on the standby (approximate searches; round 20, B2).

Each variant starts from nothing. A primary loads the first FOLLOW_FIRST rows (250,000) of Cohere 1M as
halfvec(768) and builds the index (halfvec_cosine_ops). An async hot standby is made from it with pg_basebackup and
streams through a slot (hot_standby_feedback on, as in gaptest.py). The standby answers one query before the test,
so it has its cache, as a standby in service has.

Then for FOLLOW_SECONDS (300): one writer inserts rows into the primary from row FOLLOW_FIRST on, at FOLLOW_WRITES
rows a second (1,000), in COPYs of 100 rows, open-loop (it falls behind if a COPY takes longer than its share of
the second; the rate it reached is logged). At the same time 100 clients query the standby, 100 queries a second
with a 500 ms statement_timeout, as in gaptest.py (its Load class):
  SELECT id FROM t ORDER BY embedding <=> $1::halfvec LIMIT 10
The queries go on FOLLOW_TAIL (30) seconds after the writer stops, so that the last fold reaches the standby.

A sampler reads the primary's fold number (calipers_index_info) every 0.5 s. The standby's log gives each
fold-forward: when it ended, from which fold to which, and how long it took. A second is bad when a query due in it
timed out or failed, or its p99 was over 50 ms. Logged: bad seconds; timeouts; p50 and p99; the primary's folds and
the standby's fold-forwards (count, total and longest seconds); the bad seconds that fall within a fold-forward
(from its start less 1 s to its end plus 1 s) and those that do not; the rows the writer inserted and its rate.

Servers: as gaptest.py (its helpers: the Postgres of VECBENCH_PG, as the OS user vecbench, on 127.0.0.1 ports
28950-28951, no Unix socket, data under /root/vecbench/gap, all stopped and removed at the end, on an error too).
A variant needs about 4 GB of disk at its peak.

A checker (round 20, B2) asks the standby one more query every FOLLOW_CHECK_S seconds (2; 0: none), by the index
and then by a sequential scan in the same REPEATABLE READ snapshot: for exact searches it counts the queries whose 10
distances differ; at calipers.recall below 1 it gives the mean recall of the index's 10 against the scan's. A sampler
reads the size of each node's pg_calipers directory every second and logs the largest (round 20, B3).

Knobs: FOLLOW_FIRST (250000), FOLLOW_SECONDS (300), FOLLOW_WRITES (1000 rows a second), FOLLOW_TAIL (30),
FOLLOW_BATCH (100), FOLLOW_CHECK_S (2), and gaptest.py's GAP_RATE, GAP_CLIENTS, GAP_TIMEOUT for the queries.

Usage, as root:
  .venv/bin/python -I lab/vec/followtest.py calipers calipers_preload hnsw
"""
import os, re, shutil, signal, subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np

from common import Dataset, log
import gaptest as g
import multinode as mn
import ops

FIRST = int(os.environ.get("FOLLOW_FIRST", "250000"))
SECONDS = float(os.environ.get("FOLLOW_SECONDS", "300"))
WRITES = float(os.environ.get("FOLLOW_WRITES", "1000"))
TAIL = float(os.environ.get("FOLLOW_TAIL", "30"))
BATCH = int(os.environ.get("FOLLOW_BATCH", "100"))
CHECK_S = float(os.environ.get("FOLLOW_CHECK_S", "2"))
VARIANTS = ("calipers", "calipers_preload", "hnsw", "calipers_large", "calipers_recall")
STANDBY_CONF = {"calipers_large": "calipers.view_rows_max = 0\n", "calipers_recall": "calipers.recall = 0.95\n"}
P, S, T, IDX = g.P, g.S, g.T, g.IDX
VIEW = re.compile(r"searches read the cache of fold \d+ \((\d+) of its rows alive\) and (\d+) records past it .*\(view made by (a scan|the fold-forward) in ([\d.]+) s")
FORWARD = re.compile(r"folded the cache of index (\d+) forward from fold (\d+) to fold (\d+) \((\d+) rows\) in ([\d.]+) s")
LABEL = ""


def setup(variant, ds, f):
    """The primary with FIRST rows and the index, and a streaming standby that has answered one query."""
    g.pg("initdb", "-D", P[0], "-U", "bench", "--no-sync", "--data-checksums")
    gv = {"calipers": "steady", "calipers_preload": "steady_preload", "hnsw": "steady_hnsw", "calipers_large": "steady", "calipers_recall": "steady"}[variant]
    with open(P[0] / "postgresql.conf", "a") as fh:
        fh.write(g.conf(P[1], gv))
    g.start(P)
    am = "hnsw" if variant == "hnsw" else "calipers"
    with mn.connect(g.ci(P)) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
        c.execute(f"CREATE TABLE {T} (id int PRIMARY KEY, embedding halfvec({ds.d}))")
        c.execute(f"ALTER TABLE {T} ALTER COLUMN embedding SET STORAGE PLAIN")
        ops.copy_rows(c, np.arange(FIRST, dtype=np.int32), np.asarray(ds.base[:FIRST]), table=T, half=True)
        t0 = time.time()
        c.execute(f"CREATE INDEX {IDX} ON {T} USING {am} (embedding halfvec_cosine_ops)")
        f["build_s"] = f"{time.time() - t0:.1f}"
        c.execute(f"VACUUM ANALYZE {T}")
        c.execute("CHECKPOINT")
        oid = c.execute(f"SELECT '{IDX}'::regclass::oid").fetchone()[0]
    g.pg("pg_basebackup", "-h", "127.0.0.1", "-p", P[1], "-U", "bench", "-D", S[0], "-X", "stream", "-c", "fast",
         "-R", "-C", "-S", "gap_standby")
    mn.auto_conf(S, f"port = {S[1]}\n" + STANDBY_CONF.get(variant, ""))
    g.start(S)
    with mn.connect(g.ci(P)) as c:
        lsn = ops.lsn_int(c.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0])
    if mn.wait_replay(g.ci(S), lsn) is None:
        sys.exit("the standby did not replay the primary's WAL within 600 s")
    with mn.connect(g.ci(S)) as c:
        t0 = time.time()
        c.execute(g.SQL, (LITS[0],)).fetchall()
        f["warm_s"] = f"{time.time() - t0:.2f}"
    g.say(f"[{variant}] primary: {FIRST} rows, index built in {f['build_s']} s; standby streaming, first query {f['warm_s']} s")
    return oid, am


def fold_of(c):
    return ops.info(c, IDX)["fold"]


def writer(ds, am, t0, stop_at, out):
    """Inserts rows FIRST.. into the primary at WRITES rows a second, in COPYs of BATCH; samples the fold number."""
    lat, folds, i = [], [], FIRST
    with mn.connect(g.ci(P)) as c, mn.connect(g.ci(P)) as m:
        last_fold, next_sample = (fold_of(m) if am == "calipers" else None), 0.0
        k = 0
        while time.time() < stop_at and i + BATCH <= ds.n:
            due = t0 + k * BATCH / WRITES
            now = time.time()
            if am == "calipers" and now >= next_sample:
                fo = fold_of(m)
                if fo != last_fold:
                    folds.append((now, last_fold, fo))
                    last_fold = fo
                next_sample = now + 0.5
            if due > now:
                time.sleep(min(due - now, 0.05))
                continue
            s = time.time()
            ops.copy_rows(c, np.arange(i, i + BATCH, dtype=np.int32), np.asarray(ds.base[i:i + BATCH]), table=T, half=True)
            lat.append(time.time() - s)
            i += BATCH
            k += 1
        out.update(inserted=i - FIRST, write_s=time.time() - t0, lat=lat, folds=folds)
        if am == "calipers":
            # (the folds the last inserts started: they reach the standby in the tail)
            end = time.time() + TAIL - 5
            while time.time() < end:
                fo = fold_of(m)
                if fo != last_fold:
                    folds.append((time.time(), last_fold, fo))
                    last_fold = fo
                time.sleep(0.5)


def checker(stop_at, out, approximate):
    """Every CHECK_S seconds, one query on the standby by the index and by a sequential scan in one snapshot."""
    sql = f"SELECT id, embedding <=> %s::halfvec AS d FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
    checks, differ, recalls, errors, i = 0, 0, [], [], 0
    while time.time() < stop_at:
        t = time.time()
        q = LITS[(i * 7919) % len(LITS)]
        i += 1
        try:
            with mn.connect(g.ci(S)) as c:
                c.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                c.execute("SET LOCAL statement_timeout = '60s'")
                c.execute("SET LOCAL enable_seqscan = off")
                a = c.execute(sql, (q, q)).fetchall()
                c.execute("SET LOCAL enable_indexscan = off")
                c.execute("SET LOCAL enable_bitmapscan = off")
                c.execute("SET LOCAL enable_seqscan = on")
                b = c.execute(sql, (q, q)).fetchall()
                c.execute("COMMIT")
            checks += 1
            if approximate:
                recalls.append(len({r[0] for r in a} & {r[0] for r in b}) / max(len(b), 1))
            elif [round(r[1], 6) for r in a] != [round(r[1], 6) for r in b] or len({r[0] for r in a}) != len(a):
                differ += 1
        except Exception as e:  # (a failed check is counted, not the end of the run)
            errors.append(str(e).splitlines()[0][:120])
        time.sleep(max(0.0, CHECK_S - (time.time() - t)))
    out.update(checks=checks, differ=differ, recall=f"{np.mean(recalls):.4f}" if recalls else "-",
               recall_min=f"{min(recalls):.2f}" if recalls else "-", check_errors=len(errors), check_error=errors[:1])


def sizes(stop_at, out):
    """The largest size of each node's pg_calipers directory, read every second."""
    def du(d):
        n = 0
        for root, _, files in os.walk(d):
            for name in files:
                try:
                    n += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
        return n
    while time.time() < stop_at:
        for k, node in (("primary", P), ("standby", S)):
            out[k] = max(out.get(k, 0), du(node[0] / "pg_calipers"))
        time.sleep(1.0)


def run(variant, ds):
    f = {}
    oid, am = setup(variant, ds, f)
    t0 = time.time()
    stop_w = t0 + SECONDS
    load = g.Load(g.ci(S), LITS, t0, stop_w + TAIL)
    w, chk, du = {}, {}, {}
    wt = threading.Thread(target=writer, args=(ds, am, t0, stop_w, w), daemon=True)
    ct = threading.Thread(target=checker, args=(stop_w + TAIL, chk, variant in ("hnsw", "calipers_recall")), daemon=True)
    dt = threading.Thread(target=sizes, args=(stop_w + TAIL, du), daemon=True)
    load.start()
    wt.start()
    dt.start()
    if CHECK_S > 0:
        ct.start()
    try:
        while time.time() < load.stop_at:
            time.sleep(0.5)
    finally:
        if load.stop_at > time.time():
            load.abort()
        load.finish()
        wt.join(timeout=TAIL + 60)
        if CHECK_S > 0:
            ct.join(timeout=90)
        dt.join(timeout=30)
    text = g.log_text(S)
    plog = g.log_text(P)
    rows = sorted(load.rows)
    by = g.per_second(rows, t0)
    bad = sorted(s for s, v in by.items()
                 if any(k != "ok" for _, k in v) or np.percentile([x for x, k in v if k in ("ok", "timeout")] or [0.0], 99) > 0.05)
    fwd = []
    for l in text.splitlines():
        m = FORWARD.search(l)
        if m and int(m[1]) == oid:
            e = g.stamp(l)
            if e is not None and e >= t0 - 1:
                fwd.append((e - t0, int(m[2]), int(m[3]), int(m[4]), float(m[5])))
    views = [(m[3], float(m[4]), int(m[1]), int(m[2])) for l in text.splitlines() for m in [VIEW.search(l)] if m and (g.stamp(l) or 0) >= t0 - 1]
    inside = set()
    for e, _, _, _, took in fwd:
        inside.update(range(int(e - took - 1), int(e + 1) + 1))
    bad_in = [s for s in bad if s in inside]
    lat = np.array(w.get("lat") or [0.0])
    a = g.window(rows)
    f.update(seconds=f"{SECONDS:g}", writes_asked=f"{WRITES:g}", inserted=w.get("inserted", 0),
             writes_reached=f"{w.get('inserted', 0) / max(w.get('write_s', 1.0), 1e-9):.0f}",
             copy_p50_ms=g.ms(np.percentile(lat, 50)), copy_p99_ms=g.ms(np.percentile(lat, 99)),
             primary_folds=len(w.get("folds", [])), forwards=len(fwd), forward_s_sum=f"{sum(x[4] for x in fwd):.1f}",
             forward_s_max=f"{max((x[4] for x in fwd), default=0):.1f}", due=load.due, sent=len(rows),
             completed=sum(r[3] == "ok" for r in rows), timeouts=a[3], errors=sum(r[3] == "error" for r in rows),
             p50_ms=a[1], p99_ms=a[2], bad_seconds=len(bad), bad_in_forward=len(bad_in), bad_elsewhere=len(bad) - len(bad_in),
             views=len(views), views_by_scan=sum(v[0] == "a scan" for v in views),
             view_s_max=f"{max((v[1] for v in views), default=0):.2f}", view_s_mean=f"{np.mean([v[1] for v in views]) if views else 0:.2f}",
             checks=chk.get("checks", 0), check_differ=chk.get("differ", 0), check_recall=chk.get("recall", "-"),
             check_recall_min=chk.get("recall_min", "-"), check_errors=chk.get("check_errors", 0),
             primary_cache_max_mb=du.get("primary", 0) >> 20, standby_cache_max_mb=du.get("standby", 0) >> 20,
             run_s=f"{time.time() - t0:.1f}", log_issues=len(g.issues(text)) + len(g.issues(plog)))
    g.say(f"[{variant}] writer: {f['inserted']} rows in {SECONDS:g} s ({f['writes_reached']} a second of {WRITES:g} asked), "
          f"COPY p50 {f['copy_p50_ms']} ms, p99 {f['copy_p99_ms']} ms; primary folds {f['primary_folds']}")
    g.say(f"[{variant}] standby: {f['due']} queries due, {f['completed']} answered, {f['timeouts']} timeouts, {f['errors']} errors; "
          f"p50 {a[1]} ms, p99 {a[2]} ms; {len(bad)} bad seconds of {int(SECONDS + TAIL)}, {len(bad_in)} of them within a "
          f"fold-forward; fold-forwards {len(fwd)}, {f['forward_s_sum']} s in all, longest {f['forward_s_max']} s")
    g.say(f"[{variant}] views made: {f['views']} ({f['views_by_scan']} by a scan), in {f['view_s_mean']} s on average, at most {f['view_s_max']} s"
          + (f"; the last over {views[-1][2]} rows of its file and {views[-1][3]} records past it" if views else ""))
    g.say(f"[{variant}] checks: {f['checks']} by the index and a scan in one snapshot, {f['check_differ']} differ, recall "
          f"{f['check_recall']} (lowest {f['check_recall_min']}), {f['check_errors']} failed {chk.get('check_error', [])}; "
          f"pg_calipers directories at most {f['primary_cache_max_mb']} MB (primary), {f['standby_cache_max_mb']} MB (standby)")
    for e, a0, b0, n, took in fwd:
        g.say(f"[{variant}]   fold-forward ended at {e:6.1f} s: fold {a0} -> {b0}, {n} rows, {took:.1f} s")
    if load.errors:
        g.say(f"[{variant}] client errors: " + "; ".join(f"{k} x{v}" for k, v in sorted(load.errors.items(), key=lambda x: -x[1])[:5]))
    print("   s  sent    ok  timeout  error  p50_ms  p99_ms", flush=True)
    for s0 in range(0, max(by) + 1 if by else 0, 10):
        v = [x for s in range(s0, s0 + 10) for x in by.get(s, [])]
        lt = [x for x, k in v if k in ("ok", "timeout")]
        p = (g.ms(np.percentile(lt, 50)), g.ms(np.percentile(lt, 99))) if lt else ("-", "-")
        print(f"{s0:4d} {len(v):5d} {sum(k == 'ok' for _, k in v):5d} {sum(k == 'timeout' for _, k in v):8d} "
              f"{sum(k == 'error' for _, k in v):6d} {p[0]:>7} {p[1]:>7}", flush=True)
    for l in (g.issues(plog) + g.issues(text))[:8]:
        print(f"  log issue: {l[:240]}", flush=True)
    return f


def main():
    global LABEL, LITS
    if os.geteuid() != 0:
        sys.exit("run as root (the servers run as vecbench through runuser)")
    variants = sys.argv[1:] or list(VARIANTS)
    if [v for v in variants if v not in VARIANTS]:
        sys.exit(f"usage: followtest.py [{' | '.join(VARIANTS)}] ...")
    lib = Path(subprocess.run([str(g.BIN / "pg_config"), "--pkglibdir"], capture_output=True, text=True).stdout.strip()) / "pg_calipers.so"
    md5 = subprocess.run(["md5sum", str(lib)], capture_output=True, text=True).stdout[:8]
    LABEL = os.environ.get("RUN_LABEL") or f"pg_calipers library {md5}"
    ds = Dataset("cohere-1m")
    if FIRST + SECONDS * WRITES > ds.n:
        sys.exit("FOLLOW_FIRST + FOLLOW_SECONDS x FOLLOW_WRITES passes the data set's rows")
    LITS = ["[" + ",".join(f"{x:.6g}" for x in q) + "]" for q in ds.queries]
    g.say(f"{g.PGROOT}: {LABEL}; {FIRST} rows built, {WRITES:g} inserts a second for {SECONDS:g} s; standby queries "
          f"{g.RATE:g} a second from {g.CLIENTS} clients, timeout {g.TIMEOUT}; variants {' '.join(variants)}")
    signal.signal(signal.SIGTERM, g.on_term)
    try:
        for v in variants:
            g.clean()
            busy = [p for p in (P[1], S[1]) if not g.port_free(p)]
            free = shutil.disk_usage(g.DIR.parent).free
            try:
                if busy:
                    sys.exit(f"ports {busy} are in use by something else")
                if free < 4 << 30:
                    sys.exit(f"{free >> 20} MB free under {g.DIR.parent}, under the 4 GB a variant may take")
                g.DIR.mkdir(parents=True)
                ops.own(g.DIR)
                f = run(v, ds)
                log("follow", f"cohere-1m-{FIRST // 1000}k", engine="hnsw" if v == "hnsw" else "calipers", build=LABEL,
                    variant=v, built=FIRST, rate=f"{g.RATE:g}", clients=g.CLIENTS, timeout=g.TIMEOUT, **f)
            except (SystemExit, Exception) as e:
                msg = re.sub(r"\s+", " ", str(e.code if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}")).strip()[:300]
                g.say(f"[{v}] failed: {msg}")
                log("follow", f"cohere-1m-{FIRST // 1000}k", engine="hnsw" if v == "hnsw" else "calipers", build=LABEL,
                    variant=v, built=FIRST, error=msg)
            finally:
                g.clean()
    finally:
        g.clean()


LITS = []

if __name__ == "__main__":
    main()
