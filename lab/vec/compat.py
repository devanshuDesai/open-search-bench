"""Binary upgrade, downgrade and pg_upgrade across two pg_calipers commits.

  COMPAT_OLD_SO=... COMPAT_NEW_SO=... COMPAT_NEW_SQL=... python -I lab/vec/compat.py

Two copies of one Postgres 18 install (VECBENCH_PG, default ~/vecbench/pg-sb), the old commit's
pg_calipers.so in one and the new commit's in the other, run one cluster in turn:

  P0 old  CREATE EXTENSION with the old SQL (COMPAT_OLD_SQL, or the new SQL less the C functions
          the old library lacks); tables a5 and a4 indexed, rows inserted, folded
  P1 new  the same data directory under the new library (a binary upgrade): a5, a4 checked,
          rows inserted and folded; b5 and b4 indexed by the new library, rows inserted, folded
  P2 old  the same data directory under the old library again (a downgrade): every table
  P2r old  the way back after a downgrade: each index made again by REINDEX under the old
          library, then the same checks
  P3 new  pg_upgrade --link from P2r's cluster (old library) to a new cluster (new library)

Tables (COMPAT_ROWS rows of the dataset, id, embedding, t = id % 10), one calipers index each:
  a5, b5  vector, format 5 (the default)          a4, b4  halfvec, format 4 (codes_in_pages = true)
The a tables' indexes are built by the old library, the b tables' by the new one.

Checks for each table, in each phase, after its inserts and fold:
  exact     for COMPAT_NQ queries, with and without `WHERE t = 3`: the index's top 10 at
            calipers.recall = 1 against a sequential scan's, by distance (a row missed or out of
            order counts once a query)
  recall    the index's top 10 at calipers.recall = 0.95 against the sequential scan's
  plan      how many of the index's searches were planned without it (a format 5 index whose cache
            file is lost is left out of plans until a background worker makes the file again)
  errors    any error a step raised (it is logged, and the test goes on)
and, at the end of each phase, whether the server's log has a crash (a backend killed by a
signal, a PANIC) in it. One log.tsv row per table and phase (`compat`).
"""
import os, re, shutil, subprocess, sys, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

SRC = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-sb")).expanduser().resolve() / "18.7"
OLD_SO, NEW_SO, NEW_SQL = (Path(os.environ[k]) for k in ("COMPAT_OLD_SO", "COMPAT_NEW_SO", "COMPAT_NEW_SQL"))
OLD_SQL = os.environ.get("COMPAT_OLD_SQL")
OLD_NAME, NEW_NAME = os.environ.get("COMPAT_OLD_NAME", "old"), os.environ.get("COMPAT_NEW_NAME", "new")
ROOT = Path("/root/vecbench/compat")  # disposable: removed at the start
INSTALL = {"old": ROOT / "old" / "18.7", "new": ROOT / "new" / "18.7"}
DS = os.environ.get("COMPAT_DS", "cohere-1m")
ROWS = int(os.environ.get("COMPAT_ROWS", "50000"))
ADD = int(os.environ.get("COMPAT_ADD", "3000"))  # rows inserted into each table in each phase
NQ = int(os.environ.get("COMPAT_NQ", "20"))
PORT = 28951
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
TABLES = {"a5": ("vector", ""), "a4": ("halfvec", " WITH (codes_in_pages = true)"),
          "b5": ("vector", ""), "b4": ("halfvec", " WITH (codes_in_pages = true)")}
ds = Dataset(DS)
next_id = {t: ROWS for t in TABLES}  # the next row each table is given
problems = []


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def run(*args, cwd=None, check=True):
    r = subprocess.run(AS + [str(a) for a in args], capture_output=True, text=True, cwd=cwd)
    if check and r.returncode:
        sys.exit(f"{args[0]} failed ({r.returncode}): {r.stdout[-2000:]}{r.stderr[-2000:]}")
    return r


def make_installs():
    for side, so in (("old", OLD_SO), ("new", NEW_SO)):
        shutil.copytree(SRC, INSTALL[side], symlinks=True)
        lib = INSTALL[side] / "lib" / "postgresql" / "pg_calipers.so"
        lib.unlink()
        shutil.copyfile(so, lib)
        lib.chmod(0o755)
    ext = Path("share") / "postgresql" / "extension" / "pg_calipers--0.3.0.sql"
    new_sql = NEW_SQL.read_text()
    (INSTALL["new"] / ext).write_text(new_sql)
    if OLD_SQL:
        old_sql = Path(OLD_SQL).read_text()
    else:  # the new SQL less each C function whose symbol the old library does not have
        syms = set(run("nm", "-D", "--defined-only", OLD_SO).stdout.split())
        blocks = re.split(r"(?=^-- pg_calipers::)", new_sql, flags=re.M)
        keep = []
        for b in blocks:
            m = re.search(r"AS 'MODULE_PATHNAME', '(\w+)'", b)
            if m and m.group(1) not in syms and b.lstrip().startswith("-- pg_calipers::"):
                say(f"old SQL: leaves out {m.group(1)} (not in the old library)")
                continue
            keep.append(b)
        old_sql = "".join(keep)
    (INSTALL["old"] / ext).write_text(old_sql)


def initdb(side, d):
    d.mkdir(mode=0o700, parents=True)
    if AS:
        import pwd
        o = pwd.getpwnam("vecbench")
        os.chown(d, o.pw_uid, o.pw_gid)
    run(INSTALL[side] / "bin" / "initdb", "-D", d, "-U", "bench")
    with open(d / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORT}\nunix_socket_directories = ''\nshared_buffers = 512MB\n"
                "shared_preload_libraries = 'pg_calipers'\njit = off\nmax_parallel_workers_per_gather = 0\nmax_wal_size = 2GB\n")


def start(side, d):
    run(INSTALL[side] / "bin" / "pg_ctl", "-D", d, "-l", d / "log", "-w", "start")


def stop(side, d):
    run(INSTALL[side] / "bin" / "pg_ctl", "-D", d, "-m", "fast", "-w", "stop", check=False)


def connect(register=True):
    c = psycopg.connect(f"host=localhost port={PORT} user=bench dbname=postgres", autocommit=True, prepare_threshold=None)
    if register:
        register_vector(c)
    return c


def vec(typ, v):
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


def load(c, t):
    """The first table by COPY; the others from it (a cast to halfvec for a4 and b4)."""
    typ, _ = TABLES[t]
    c.execute(f"CREATE TABLE {t} (id int PRIMARY KEY, embedding {typ}({ds.d}), t int)")
    if t == "a5":
        with c.cursor().copy(f"COPY {t} (id, embedding, t) FROM STDIN") as cp:
            for i in range(ROWS):
                cp.write_row((i, vec(typ, ds.base[i]), i % 10))
    else:
        c.execute(f"INSERT INTO {t} SELECT id, embedding::{typ}({ds.d}), t FROM a5")
    c.execute(f"VACUUM ANALYZE {t}")


def build(c, t):
    typ, opts = TABLES[t]
    c.execute("SET maintenance_work_mem = '1GB'")
    c.execute(f"CREATE INDEX {t}_calipers ON {t} USING calipers (embedding {typ}_cosine_ops, t){opts}")


def insert_and_fold(c, t):
    typ, _ = TABLES[t]
    a = next_id[t]
    for s in range(a, a + ADD, 100):
        rows = [(i, vec(typ, ds.base[i]), i % 10) for i in range(s, min(s + 100, a + ADD))]
        with c.cursor() as cur:
            cur.executemany(f"INSERT INTO {t} (id, embedding, t) VALUES (%s, %s::{typ}, %s)", rows)
    next_id[t] = a + ADD
    c.execute(f"SELECT calipers_fold('{t}_calipers'::regclass)")


def top(c, t, q, where, index, recall):
    typ, _ = TABLES[t]
    c.execute("SET enable_seqscan = %s" % ("off" if index else "on"))
    c.execute("SET enable_indexscan = %s" % ("on" if index else "off"))
    c.execute("SET enable_bitmapscan = off")
    if index:
        c.execute(f"SET calipers.recall = {recall}")
    sql = f"SELECT id, embedding <=> %s::{typ} FROM {t} {where} ORDER BY embedding <=> %s::{typ} LIMIT 10"
    v = vec(typ, q)
    used = None
    if index:  # (a format 5 index whose cache file is lost is left out of plans until a worker makes it again)
        used = f"{t}_calipers" in "\n".join(r[0] for r in c.execute("EXPLAIN " + sql, (v, v)).fetchall())
    return c.execute(sql, (v, v)).fetchall(), used


def check(c, t):
    """(searches whose exact answer differs, searches, mean recall at 0.95, searches planned without the index)"""
    bad, rec, n, table = 0, [], 0, 0
    for qi in range(NQ):
        q = ds.queries[qi]
        for where in ("", "WHERE t = 3"):
            truth, _ = top(c, t, q, where, False, 1)
            exact, u1 = top(c, t, q, where, True, 1)
            near, u2 = top(c, t, q, where, True, 0.95)
            table += (not u1) + (not u2)
            n += 1
            if len(exact) != len(truth) or any(abs(a[1] - b[1]) > 1e-6 for a, b in zip(exact, truth)):
                bad += 1
            ids = {r[0] for r in truth}
            rec.append(len(ids & {r[0] for r in near}) / max(1, len(ids)))
    return bad, n, float(np.mean(rec)), table


def crashes(d, since):
    text = (d / "log").read_text(errors="replace")[since:]
    return [l for l in text.splitlines() if re.search(r"terminated by signal|PANIC|was terminated by exception|server process .* exited with exit code [^01]", l)]


def phase(name, side, d, tables, build_tables=(), insert=True, verify=False, reindex=False):
    lib = OLD_NAME if side == "old" else NEW_NAME
    say(f"{name}: {lib} library ({side}); tables {', '.join(tables)}")
    since = (d / "log").stat().st_size if (d / "log").exists() else 0
    start(side, d)
    c = connect()
    for t in tables:
        err = []
        try:
            if t in build_tables:
                t0 = time.perf_counter()
                build(c, t)
                say(f"  {t}: built in {time.perf_counter() - t0:.1f} s")
        except Exception as e:
            err.append(f"build: {e}".splitlines()[0])
        if reindex:
            try:
                t0 = time.perf_counter()
                c.execute(f"REINDEX INDEX {t}_calipers")
                say(f"  {t}: REINDEX in {time.perf_counter() - t0:.1f} s")
            except Exception as e:
                err.append(f"reindex: {e}".splitlines()[0])
                c = connect()
        bad0 = rec0 = n0 = tp0 = None
        try:
            bad0, n0, rec0, tp0 = check(c, t)  # before this phase writes anything
        except Exception as e:
            err.append(f"check before: {e}".splitlines()[0])
        if insert:
            try:
                insert_and_fold(c, t)
            except Exception as e:
                err.append(f"insert/fold: {e}".splitlines()[0])
                c = connect()
        bad = rec = n = tp = None
        try:
            bad, n, rec, tp = check(c, t)
        except Exception as e:
            err.append(f"check after: {e}".splitlines()[0])
            c = connect()
        ver = ""
        if verify:
            try:
                rows = c.execute(f"SELECT \"check\", ok FROM calipers_verify('{t}_calipers'::regclass, 50)").fetchall()
                ver = ";".join(f"{a}={b}" for a, b in rows)
            except Exception as e:
                ver = "error"
                err.append(f"calipers_verify: {e}".splitlines()[0])
        rows = c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        say(f"  {t}: exact before {bad0}/{n0} differ, recall {rec0}, planned without the index {tp0}; after {ADD} inserts and a fold "
            f"{bad}/{n} differ, recall {rec}, without the index {tp}; rows {rows}; verify {ver or '-'}; errors {err or '-'}")
        if err or bad0 or bad:
            problems.append((name, t, bad0, bad, err))
        log("compat", f"{DS}/{ROWS // 1000}k", phase=name, library=lib, table=t, typ=TABLES[t][0], format=4 if t.endswith("4") else 5,
            built_by=OLD_NAME if t.startswith("a") else NEW_NAME, rows=rows,
            exact_differ_before=bad0 if bad0 is not None else "-", recall_before=f"{rec0:.4f}" if rec0 is not None else "-",
            exact_differ_after=bad if bad is not None else "-", recall_after=f"{rec:.4f}" if rec is not None else "-", nq=n or n0 or 0,
            table_plans_before=tp0 if tp0 is not None else "-", table_plans_after=tp if tp is not None else "-",
            verify=ver or "-", errors=" | ".join(err) or "-")
    c.close()
    stop(side, d)
    cr = crashes(d, since)
    say(f"  {name}: server log crash lines: {len(cr)}" + (f": {cr[:3]}" if cr else ""))
    if cr:
        problems.append((name, "server", None, None, cr[:3]))
    log("compat_server", f"{DS}/{ROWS // 1000}k", phase=name, library=lib, crash_lines=len(cr), first=(cr[0][:200] if cr else "-"))


def main():
    if subprocess.run(["pgrep", "-f", "postgres -D|/bin/postgres"], capture_output=True).returncode == 0:
        sys.exit("a Postgres server runs: stop it first")
    if ROOT.exists():
        subprocess.run(["rm", "-rf", "--", "/root/vecbench/compat"], check=True)
    ROOT.mkdir()
    os.chmod(ROOT, 0o755)
    make_installs()
    if AS:
        import pwd
        o = pwd.getpwnam("vecbench")
        os.chown(ROOT, o.pw_uid, o.pw_gid)
    a, b = ROOT / "a", ROOT / "b"
    initdb("old", a)
    start("old", a)
    with connect(register=False) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
        for t in TABLES:
            load(c, t)
        say(f"loaded {len(TABLES)} tables of {ROWS} rows")
    stop("old", a)
    phase("P0", "old", a, ["a5", "a4"], build_tables=("a5", "a4"))
    phase("P1", "new", a, ["a5", "a4", "b5", "b4"], build_tables=("b5", "b4"), verify=True)
    phase("P2", "old", a, ["a5", "a4", "b5", "b4"])
    phase("P2r", "old", a, ["a5", "a4", "b5", "b4"], reindex=True)
    initdb("new", b)
    say("pg_upgrade --link from the old library's cluster to the new library's")
    r = run(INSTALL["new"] / "bin" / "pg_upgrade", "-b", INSTALL["old"] / "bin", "-B", INSTALL["new"] / "bin", "-d", a, "-D", b,
            "-p", PORT, "-P", PORT + 1, "-U", "bench", "--link", cwd=b, check=False)
    say(f"  pg_upgrade exit {r.returncode}: {r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ''}")
    log("compat_upgrade", f"{DS}/{ROWS // 1000}k", old=OLD_NAME, new=NEW_NAME, exit=r.returncode,
        tail=(r.stdout.strip().splitlines() or ["-"])[-1][:200])
    if r.returncode:
        print(r.stdout[-3000:], r.stderr[-2000:])
        problems.append(("P3", "pg_upgrade", None, None, [f"exit {r.returncode}"]))
    else:
        phase("P3", "new", b, ["a5", "a4", "b5", "b4"], verify=True)
    say(f"problems: {len(problems)}")
    for p in problems:
        say("  ", p)


def stop_all():
    """Stops whichever test cluster runs (after an error too)."""
    for d in (ROOT / "a", ROOT / "b"):
        if (d / "postmaster.pid").exists():
            for side in ("old", "new"):
                if (INSTALL[side] / "bin" / "pg_ctl").exists():
                    r = run(INSTALL[side] / "bin" / "pg_ctl", "-D", d, "-m", "fast", "-w", "stop", check=False)
                    if r.returncode == 0:
                        break


if __name__ == "__main__":
    try:
        main()
    finally:
        stop_all()
