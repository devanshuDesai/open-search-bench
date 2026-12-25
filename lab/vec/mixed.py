"""A primary and a streaming standby on two pg_calipers builds, each way round.

  MIXED_OLD_SO=... MIXED_NEW_SO=... MIXED_NEW_SQL=... python -I lab/vec/mixed.py

Two copies of one Postgres 18 install (VECBENCH_PG, default ~/vecbench/pg-sb), the old build's
pg_calipers.so in one and the new build's in the other (as `compat.py` makes them). The new build
writes read checks (PROVEN07, a model of version 2) unless an index has `read_checks = false`;
the old build reads neither.

  A  primary new, standby old. Tables:
       c5  vector, format 5, read checks (the new build's default)
       n5  vector, format 5, read_checks = false
       c4  halfvec, format 4 (codes_in_pages), read checks
       n4  halfvec, format 4, read_checks = false
     A1 the standby checks each table after the builds; A2 after inserts and a fold on the
     primary; A3 after the standby restarts under the new build.
  B  primary old, standby new. Tables o5 (format 5) and o4 (format 4), built by the old build.
     B1 the standby checks them; B2 after the primary restarts under the new build and inserts
     and folds (a fold keeps the old layout); B3 after a REINDEX on the primary (now PROVEN07).

A check, on the standby, for each table: for MIXED_NQ queries, with and without `WHERE t = 3`,
the index's top 10 at calipers.recall = 1 against a sequential scan's (in one snapshot), the
searches planned without the index, and any ERROR (its first line). The standby's log is
searched for crashes after each step. One log.tsv row per table and step (`mixed`).
"""
import os, re, shutil, subprocess, sys, time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log

SRC = Path(os.environ.get("VECBENCH_PG", "~/vecbench/pg-sb")).expanduser().resolve() / "18.7"
OLD_SO, NEW_SO, NEW_SQL = (Path(os.environ[k]) for k in ("MIXED_OLD_SO", "MIXED_NEW_SO", "MIXED_NEW_SQL"))
OLD_NAME, NEW_NAME = os.environ.get("MIXED_OLD_NAME", "old"), os.environ.get("MIXED_NEW_NAME", "new")
ROOT = Path("/root/vecbench/mixed")  # disposable: removed at the start
INSTALL = {"old": ROOT / "old" / "18.7", "new": ROOT / "new" / "18.7"}
DS = os.environ.get("MIXED_DS", "cohere-1m")
ROWS = int(os.environ.get("MIXED_ROWS", "20000"))
ADD = int(os.environ.get("MIXED_ADD", "1000"))
NQ = int(os.environ.get("MIXED_NQ", "10"))
PORTS = {"primary": 28953, "standby": 28954}
AS = ["runuser", "-u", "vecbench", "--"] if os.geteuid() == 0 else []
ds = Dataset(DS)
problems = []


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def run(*args, check=True):
    r = subprocess.run(AS + [str(a) for a in args], capture_output=True, text=True)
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
    # the old install: the new SQL less each C function whose symbol the old library lacks
    syms = set(run("nm", "-D", "--defined-only", OLD_SO).stdout.split())
    keep = [b for b in re.split(r"(?=^-- pg_calipers::)", new_sql, flags=re.M)
            if not ((m := re.search(r"AS 'MODULE_PATHNAME', '(\w+)'", b)) and m.group(1) not in syms and b.lstrip().startswith("-- pg_calipers::"))]
    (INSTALL["old"] / ext).write_text("".join(keep))


def conf(d, role):
    with open(d / "postgresql.conf", "a") as f:
        f.write(f"listen_addresses = 'localhost'\nport = {PORTS[role]}\nunix_socket_directories = ''\nshared_buffers = 256MB\n"
                "shared_preload_libraries = 'pg_calipers'\njit = off\nmax_parallel_workers_per_gather = 0\n"
                "wal_level = replica\nhot_standby = on\nmax_wal_senders = 4\ncalipers.preload = on\n")


def initdb(side, d):
    d.mkdir(mode=0o700, parents=True)
    if AS:
        import pwd
        o = pwd.getpwnam("vecbench")
        os.chown(d, o.pw_uid, o.pw_gid)
    run(INSTALL[side] / "bin" / "initdb", "-D", d, "-U", "bench")
    conf(d, "primary")
    with open(d / "pg_hba.conf", "a") as f:
        f.write("host replication bench 127.0.0.1/32 trust\n")


def standby_from(side, primary, d):
    run(INSTALL[side] / "bin" / "pg_basebackup", "-h", "localhost", "-p", PORTS["primary"], "-U", "bench", "-D", d, "-X", "stream", "-R")
    with open(d / "postgresql.conf", "a") as f:
        f.write(f"port = {PORTS['standby']}\n")


def start(side, d):
    run(INSTALL[side] / "bin" / "pg_ctl", "-D", d, "-l", d / "log", "-w", "start")


def stop(side, d):
    run(INSTALL[side] / "bin" / "pg_ctl", "-D", d, "-m", "fast", "-w", "stop", check=False)


def connect(role):
    # (vectors go as text: no type to register)
    return psycopg.connect(f"host=localhost port={PORTS[role]} user=bench dbname=postgres", autocommit=True, prepare_threshold=None)


def vec(v):
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


def caught_up(p, s, timeout=120):
    lsn = p.execute("SELECT pg_current_wal_lsn()").fetchone()[0]
    end = time.time() + timeout
    while time.time() < end:
        if s.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (lsn,)).fetchone()[0]:
            return True
        time.sleep(0.2)
    return False


def load(p, t, typ, opts):
    p.execute(f"CREATE TABLE {t} (id int PRIMARY KEY, embedding {typ}({ds.d}), t int)")
    with p.cursor().copy(f"COPY {t} (id, embedding, t) FROM STDIN") as cp:
        for i in range(ROWS):
            cp.write_row((i, vec(ds.base[i]), i % 10))
    p.execute(f"VACUUM ANALYZE {t}")
    p.execute(f"CREATE INDEX {t}_calipers ON {t} USING calipers (embedding {typ}_cosine_ops, t){' WITH (' + opts + ')' if opts else ''}")


def insert_and_fold(p, t, typ):
    a = p.execute(f"SELECT max(id) + 1 FROM {t}").fetchone()[0]
    rows = [(i, vec(ds.base[i]), i % 10) for i in range(a, a + ADD)]
    with p.cursor() as cur:
        cur.executemany(f"INSERT INTO {t} (id, embedding, t) VALUES (%s, %s::{typ}, %s)", rows)
    p.execute(f"SELECT calipers_fold('{t}_calipers'::regclass)")


def top(c, t, typ, q, where, index):
    c.execute(f"SET enable_seqscan = {'off' if index else 'on'}; SET enable_indexscan = {'on' if index else 'off'}; SET enable_bitmapscan = off; SET calipers.recall = 1")
    sql = f"SELECT id, embedding <=> %s::{typ} FROM {t} {where} ORDER BY embedding <=> %s::{typ} LIMIT 10"
    v = vec(q)
    used = f"{t}_calipers" in "\n".join(r[0] for r in c.execute("EXPLAIN " + sql, (v, v)).fetchall()) if index else None
    return c.execute(sql, (v, v)).fetchall(), used


def check(s, t, typ):
    """(searches whose answer differs, searches, planned without the index, errors, first error)"""
    bad = n = table = errors = 0
    first = ""
    for qi in range(NQ):
        for where in ("", "WHERE t = 3"):
            n += 1
            try:
                s.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                truth, _ = top(s, t, typ, ds.queries[qi], where, False)
                got, used = top(s, t, typ, ds.queries[qi], where, True)
                s.execute("COMMIT")
                table += not used
                if len(got) != len(truth) or any(abs(a[1] - b[1]) > 1e-6 for a, b in zip(got, truth)):
                    bad += 1
            except psycopg.Error as e:
                errors += 1
                first = first or str(e).splitlines()[0][:200]
                s.execute("ROLLBACK")
    return bad, n, table, errors, first


def crashes(d, since):
    text = (d / "log").read_text(errors="replace")[since:]
    return [l for l in text.splitlines() if re.search(r"terminated by signal|PANIC|was terminated by exception|server process .* exited with exit code [^01]", l)]


def checks(step, sside, sdir, tables, since):
    s = connect("standby")
    for t, (typ, _) in tables.items():
        bad, n, table, errors, first = check(s, t, typ)
        say(f"  {step} {t}: {bad} of {n} differ, {table} without the index, {errors} errors {first!r}")
        log("mixed", DS, step=step, table=t, standby=OLD_NAME if sside == "old" else NEW_NAME, rows=ROWS, searches=n,
            differ=bad, without_index=table, errors=errors, error=first)
        if bad:
            problems.append(f"{step} {t}: {bad} of {n} differ")
    s.close()
    cr = crashes(sdir, since)
    if cr:
        problems.append(f"{step}: crash {cr[:1]}")
    say(f"  {step}: standby crashes {len(cr)} {cr[:1]}")


def size(d):
    return (d / "log").stat().st_size if (d / "log").exists() else 0


def scenario_a():
    pdir, sdir = ROOT / "a-primary", ROOT / "a-standby"
    tables = {"c5": ("vector", ""), "n5": ("vector", "read_checks = false"),
              "c4": ("halfvec", "codes_in_pages = true"), "n4": ("halfvec", "codes_in_pages = true, read_checks = false")}
    say("A: primary new, standby old")
    initdb("new", pdir)
    start("new", pdir)
    p = connect("primary")
    p.execute("CREATE EXTENSION vector; CREATE EXTENSION pg_calipers")
    for t, (typ, opts) in tables.items():
        load(p, t, typ, opts)
    standby_from("new", pdir, sdir)
    start("old", sdir)
    s = connect("standby")
    assert caught_up(p, s), "the standby did not catch up"
    s.close()
    checks("A1", "old", sdir, tables, 0)
    for t, (typ, _) in tables.items():
        insert_and_fold(p, t, typ)
    s = connect("standby")
    assert caught_up(p, s), "the standby did not catch up"
    s.close()
    checks("A2", "old", sdir, tables, 0)
    since = size(sdir)
    stop("old", sdir)
    start("new", sdir)
    time.sleep(5)  # (a format 5 cache is made from the table by a worker; searches read the table meanwhile)
    checks("A3", "new", sdir, tables, since)
    p.close()
    stop("new", sdir)
    stop("new", pdir)


def scenario_b():
    pdir, sdir = ROOT / "b-primary", ROOT / "b-standby"
    tables = {"o5": ("vector", ""), "o4": ("halfvec", "codes_in_pages = true")}
    say("B: primary old, standby new")
    initdb("old", pdir)
    start("old", pdir)
    p = connect("primary")
    p.execute("CREATE EXTENSION vector; CREATE EXTENSION pg_calipers")
    for t, (typ, opts) in tables.items():
        load(p, t, typ, opts)
    standby_from("old", pdir, sdir)
    start("new", sdir)
    s = connect("standby")
    assert caught_up(p, s), "the standby did not catch up"
    s.close()
    checks("B1", "new", sdir, tables, 0)
    p.close()
    stop("old", pdir)
    start("new", pdir)
    p = connect("primary")
    for t, (typ, _) in tables.items():
        insert_and_fold(p, t, typ)
    s = connect("standby")
    assert caught_up(p, s), "the standby did not catch up"
    s.close()
    checks("B2", "new", sdir, tables, 0)
    for t in tables:
        p.execute(f"REINDEX INDEX {t}_calipers")
    s = connect("standby")
    assert caught_up(p, s), "the standby did not catch up"
    s.close()
    time.sleep(5)
    checks("B3", "new", sdir, tables, 0)
    p.close()
    stop("new", sdir)
    stop("new", pdir)


def main():
    if ROOT.exists():
        for d in ROOT.glob("*-*"):
            if (d / "postmaster.pid").exists():
                for side in ("new", "old"):
                    if (INSTALL[side] / "bin" / "pg_ctl").exists():
                        stop(side, d)
        subprocess.run(["rm", "-rf", "--", str(ROOT)], check=True)
    ROOT.mkdir(parents=True)
    if AS:
        import pwd
        o = pwd.getpwnam("vecbench")
        os.chown(ROOT, o.pw_uid, o.pw_gid)
    make_installs()
    try:
        scenario_a()
        scenario_b()
    finally:
        for d in ROOT.glob("*-*"):
            if (d / "postmaster.pid").exists():
                for side in ("new", "old"):
                    stop(side, d)
    say("problems:", problems or "none")


if __name__ == "__main__":
    main()
