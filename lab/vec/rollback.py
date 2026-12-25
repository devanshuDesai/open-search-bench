"""A library rollback drill under writes (round 13, objection 1): swap pg_calipers builds while a writer runs.

  RB_SOS=/path/new.so,/path/old.so,/path/new.so,... RB_SQL=/path/pg_calipers--0.3.0.sql python -I lab/vec/rollback.py

One cluster runs under each library of RB_SOS in turn, each in its own copy of one Postgres 18 install (VECBENCH_PG,
default ~/vecbench/pg-sb), as compat.py makes them (the SQL is RB_SQL's, less each C function a library lacks). The
first library creates two tables of RB_ROWS rows of Cohere 1M (id, embedding, t = id % 10), each with a calipers index
on (embedding, t): w5, vector, format 5 (the default); w4, halfvec, format 4 (codes_in_pages = true).

A writer process runs from the first phase to the end: one statement a transaction, in turn an INSERT of a new row,
an UPDATE of a random row's embedding and filter column, and a DELETE of a random row, on each table in turn. On an
error it records the time and the error's first line and connects again after 0.1 s. Each phase runs RB_SECONDS of
writes, then checks each table, then stops the server (pg_ctl -m fast) and starts it under the next library. Logged
for each swap: the longest time no write succeeded, from 1 s before the stop to 30 s after the start, and the errors
in that window that were not about the connection (the server stopping or starting). A writer's error under the new
library is the failure a rollback must not have.

The check, for each table, while the writer runs: RB_NQ queries, with and without `WHERE t = 3`, each in one
REPEATABLE READ transaction, the index's top 10 at calipers.recall = 1 against a sequential scan's by distance (a query
differs if a row is missing or out of order), and at calipers.recall = 0.95 the share of the true 10 found; also how
many of those searches were planned without the index (a format 5 node whose cache is not yet made answers from the
table), and the server log's crashes. One log.tsv row per phase and table (`rollback`), one per swap (`rollback_swap`).
"""
import multiprocessing as mp
import os, random, re, shutil, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

SRC = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-sb")).expanduser().resolve() / "18.7"
SOS = [Path(p) for p in os.environ["RB_SOS"].split(",")]
SQL = Path(os.environ["RB_SQL"])
ROOT = Path("/root/vecbench/rollback")  # disposable: removed at the start and the end
DATA = ROOT / "data"
ROWS = int(os.environ.get("RB_ROWS", "50000"))
SECONDS = float(os.environ.get("RB_SECONDS", "30"))
NQ = int(os.environ.get("RB_NQ", "20"))
PORT = 28920
DSN = f"host=localhost port={PORT} user=bench dbname=postgres"
TABLES = {"w5": ("vector", ""), "w4": ("halfvec", " WITH (codes_in_pages = true)")}
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
ds = Dataset("cohere-1m")


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def run(*args, check=True):
    r = subprocess.run(AS + [str(a) for a in args], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed ({r.returncode}): {r.stdout[-2000:]}{r.stderr[-2000:]}")
    return r


def md5(p):
    return subprocess.run(["md5sum", str(p)], capture_output=True, text=True).stdout[:8]


def make_installs():
    """One install per distinct library: the name is the library's md5 prefix."""
    names = []
    new_sql = SQL.read_text()
    for so in SOS:
        name = md5(so)
        names.append(name)
        inst = ROOT / name / "18.7"
        if inst.exists():
            continue
        shutil.copytree(SRC, inst, symlinks=True)
        lib = inst / "lib" / "postgresql" / "pg_calipers.so"
        lib.unlink()
        shutil.copyfile(so, lib)
        lib.chmod(0o755)
        syms = set(subprocess.run(["nm", "-D", "--defined-only", str(so)], capture_output=True, text=True).stdout.split())
        keep = []
        for b in re.split(r"(?=^-- pg_calipers::)", new_sql, flags=re.M):
            m = re.search(r"AS 'MODULE_PATHNAME', '(\w+)'", b)
            if m and m.group(1) not in syms and b.lstrip().startswith("-- pg_calipers::"):
                say(f"{name}: SQL leaves out {m.group(1)} (not in this library)")
                continue
            keep.append(b)
        (inst / "share" / "postgresql" / "extension" / "pg_calipers--0.3.0.sql").write_text("".join(keep))
    return names


def pgbin(name, tool):
    return ROOT / name / "18.7" / "bin" / tool


def connect():
    c = psycopg.connect(DSN, autocommit=True, prepare_threshold=None, connect_timeout=5)
    c.execute("SET client_encoding = 'UTF8'")
    return c


def vec(v):
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


def writer(stop, out):
    """Writes until `stop` is set; puts [(time, ok, error)] on `out`, error None for a success."""
    rng = random.Random(7)
    events, c, next_id, k = [], None, {t: ROWS + i * 10_000_000 for i, t in enumerate(TABLES)}, 0
    while not stop.is_set():
        try:
            if c is None:
                c = connect()
            t = list(TABLES)[k % 2]
            typ = TABLES[t][0]
            op = (k // 2) % 3
            if op == 0:
                i = next_id[t]
                c.execute(f"INSERT INTO {t} (id, embedding, t) VALUES (%s, %s::{typ}, %s)", (i, vec(ds.base[(i - ROWS) % ds.n]), i % 10))
                next_id[t] += 1
            elif op == 1:
                i = rng.randrange(ROWS)
                c.execute(f"UPDATE {t} SET embedding = %s::{typ}, t = %s WHERE id = %s", (vec(ds.base[rng.randrange(ds.n)]), rng.randrange(10), i))
            else:
                c.execute(f"DELETE FROM {t} WHERE id = %s", (rng.randrange(ROWS),))
            events.append((time.time(), True, None))
            k += 1
        except Exception as e:
            events.append((time.time(), False, f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"))
            try:
                c.close()
            except Exception:
                pass
            c = None
            time.sleep(0.1)
    out.put(events)


def check(c, t):
    """(queries that differ at calipers.recall = 1, queries, mean recall at 0.95, searches planned without the index)"""
    typ = TABLES[t][0]
    bad = n = table = 0
    rec = []
    for qi in range(NQ):
        v = vec(ds.queries[qi])
        for where in ("", "WHERE t = 3"):
            sql = f"SELECT id, embedding <=> %s::{typ} FROM {t} {where} ORDER BY embedding <=> %s::{typ} LIMIT 10"
            c.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
            c.execute("SET LOCAL enable_indexscan = off")
            c.execute("SET LOCAL enable_bitmapscan = off")
            truth = c.execute(sql, (v, v)).fetchall()
            c.execute("SET LOCAL enable_indexscan = on")
            c.execute("SET LOCAL enable_seqscan = off")
            res = {}
            for r in ("1", "0.95"):
                c.execute(f"SET LOCAL calipers.recall = {r}")
                plan = "\n".join(str(x[0]) for x in c.execute("EXPLAIN " + sql, (v, v)).fetchall())
                table += f"{t}_calipers" not in plan
                res[r] = c.execute(sql, (v, v)).fetchall()
            c.execute("COMMIT")
            n += 1
            exact = res["1"]
            if len(exact) != len(truth) or any(abs(a[1] - b[1]) > 1e-6 for a, b in zip(exact, truth)):
                bad += 1
            ids = {r[0] for r in truth}
            rec.append(len(ids & {r[0] for r in res["0.95"]}) / max(1, len(ids)))
    return bad, n, float(np.mean(rec)), table


def crashes(since):
    text = (DATA / "log").read_text(errors="replace")[since:]
    return [l for l in text.splitlines() if re.search(r"terminated by signal|PANIC|was terminated by exception|server process .* exited with exit code [^01]", l)]


def main():
    if ROOT.exists():
        shutil.rmtree(ROOT)
    ROOT.mkdir(parents=True)
    names = make_installs()
    say("libraries in turn:", " ".join(names))
    DATA.mkdir(mode=0o700)
    if AS:
        import pwd
        o = pwd.getpwnam("vecbench")
        os.chown(ROOT, o.pw_uid, o.pw_gid)
        os.chown(DATA, o.pw_uid, o.pw_gid)
    run(pgbin(names[0], "initdb"), "-D", DATA, "-U", "bench")
    with open(DATA / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = 512MB\n"
                "shared_preload_libraries = 'pg_calipers'\njit = off\nmax_parallel_workers_per_gather = 0\nmax_wal_size = 2GB\n")
    run(pgbin(names[0], "pg_ctl"), "-D", DATA, "-l", DATA / "log", "-w", "start")
    c = connect()
    c.execute("CREATE EXTENSION vector")
    c.execute("CREATE EXTENSION pg_calipers")
    c.execute("CREATE TABLE w5 (id int PRIMARY KEY, embedding vector(768), t int)")
    with c.cursor().copy("COPY w5 (id, embedding, t) FROM STDIN") as cp:
        for i in range(ROWS):
            cp.write_row((i, vec(ds.base[i]), i % 10))
    c.execute("CREATE TABLE w4 (id int PRIMARY KEY, embedding halfvec(768), t int)")
    c.execute("INSERT INTO w4 SELECT id, embedding::halfvec(768), t FROM w5")
    c.execute("SET maintenance_work_mem = '1GB'")
    for t, (typ, opts) in TABLES.items():
        c.execute(f"VACUUM ANALYZE {t}")
        c.execute(f"CREATE INDEX {t}_calipers ON {t} USING calipers (embedding {typ}_cosine_ops, t){opts}")
    c.close()
    stop, out = mp.Event(), mp.Queue()
    w = mp.Process(target=writer, args=(stop, out))
    w.start()
    swaps = []
    try:
        for p, name in enumerate(names):
            since = (DATA / "log").stat().st_size
            say(f"phase {p}: library {name}, {SECONDS:.0f} s of writes")
            time.sleep(SECONDS)
            c = connect()
            for t in TABLES:
                bad, n, rec, table = check(c, t)
                bad_crash = crashes(since)
                log("rollback", "cohere-1m", phase=p, library=name, table=t, differ=bad, queries=n, recall_095=f"{rec:.4f}",
                    planned_without=table, crashes=len(bad_crash), rows=c.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
            c.close()
            if p + 1 < len(names):
                t_stop = time.time()
                run(pgbin(name, "pg_ctl"), "-D", DATA, "-m", "fast", "-w", "stop")
                run(pgbin(names[p + 1], "pg_ctl"), "-D", DATA, "-l", DATA / "log", "-w", "start")
                swaps.append((p, name, names[p + 1], t_stop, time.time()))
    finally:
        stop.set()
        events = out.get(timeout=60)
        w.join(timeout=30)
        run(pgbin(names[-1], "pg_ctl"), "-D", DATA, "-m", "fast", "-w", "stop", check=False)
    oks = [e[0] for e in events if e[1]]
    say(f"writer: {len(oks)} writes, {sum(1 for e in events if not e[1])} errors")
    windows = []  # (each swap's window: from 1 s before the stop to 30 s after the start, and not past the next swap)
    for j, (p, a, b, t0, t1) in enumerate(swaps):
        end = min(t1 + 30, swaps[j + 1][3] - 1) if j + 1 < len(swaps) else t1 + 30
        windows.append((t0 - 1, end))
        span = [t0 - 1] + [t for t in oks if t0 - 1 <= t <= end] + [end]
        gap = max(np.diff(span))  # (the longest time with no write succeeding, in the window)
        errs = [e for e in events if not e[1] and t0 - 1 <= e[0] <= end]
        other = sorted({e[2] for e in errs if not re.search(r"OperationalError|AdminShutdown|terminating connection|connection|server closed|starting up|shutting down", e[2])})
        log("rollback_swap", "cohere-1m", step=f"{a}->{b}", restart_s=f"{t1 - t0:.2f}", no_write_s=f"{gap:.2f}",
            errors=len(errs), other_errors=len(other), other=("|".join(other)[:300] or "-"))
    later = sorted({e[2] for e in events if not e[1] and not any(lo <= e[0] <= hi for lo, hi in windows)})
    if later:
        say("errors away from any swap:", later[:10])
    shutil.rmtree(ROOT, ignore_errors=True)


if __name__ == "__main__":
    main()
