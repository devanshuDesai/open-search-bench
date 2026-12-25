"""SERIALIZABLE and insert-if-absent: two transactions, one held inside its INSERT by gdb.

Postgres checks an index that takes no predicate locks of its own (its access method sets
ampredlocks to false) for the SIRead locks of other transactions in index_insert, BEFORE the
access method stores the new entry (src/backend/access/index/indexam.c: CheckForSerializableConflictIn,
then aminsert). A search that starts between the two neither sees the entry (so it records no conflict
out) nor is seen by the check (so the INSERT records no conflict in). pgvector's HNSW and IVFFlat and
VectorChord's vchordrq set ampredlocks to false. pg_calipers takes its own predicate locks and checks
them after it files the row: a search that locked before the check is found by it, and one that
locks after it read the row or reads again the rows filed since it began (pg_calipers tests/once.py Z2).

Each trial, for one item (a vector of Cohere 1M not in the table):
  T1 and T2 SERIALIZABLE. T1 searches for the item (the 10 nearest rows): none is nearer than EPS.
  gdb attaches to T1's backend and holds it inside its INSERT of the item:
    hnsw: at hnswinsert (after Postgres's check);
    any index without predicate locks (generic): past the INSERT's third conflict check (the heap's,
      the primary key's, then Postgres's own for the index), at the next buffer read, inside the
      index's insert;
    calipers: at its aminsert (before it files the row), or at the INSERT's third conflict check
      (calipers's own, after it filed the row);
    control (hnsw, ivfflat, vchordrq): at the INSERT's second index_insert (the index's, after the
      primary key's), BEFORE Postgres's check: then T2's lock is there when T1 checks, and one of
      the two must fail with 40001. If it does, the window between the check and the store is the cause.
  The first trial of each hold logs the backtrace where gdb held T1 (frames), so the hold point can be checked.
  T2 searches for the item; then, either while T1 is held or after T1 goes on, inserts it if it
  found no copy. T1 commits, then T2.
Serializable: one of the two fails with 40001 (or T2 finds T1's copy), and the item has one row.
The schedule is forced: a result shows what that schedule gives, not how often it happens under load.
Logged per trial: what T2's search saw, each outcome, and the item's rows.

Needs gdb and the right to trace the backends (root). Uses serial.py's cluster, table and indexes
(ROWS, TENANTS 0 by default so each search goes through the index; IVF_PROBES 1 so the planner
uses IVFFlat on a small table; ENGINES).

Usage: VECBENCH_PG=/root/vecbench/pg-sb ROWS=20000 MODE=absent IVF_PROBES=1 \
       ENGINES=calipers,hnsw,ivfflat,vchordrq python -I lab/vec/ssi_hold.py
"""
import os, re, subprocess, sys, tempfile, threading, time
from pathlib import Path
os.environ.setdefault("MODE", "absent")
os.environ.setdefault("IVF_PROBES", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import serial as Z
from common import log
from pgvector import HalfVector
import psycopg

assert Z.ABSENT, "MODE=absent (the table needs its src column)"
TRIALS = int(os.environ.get("TRIALS", "3"))  # per hold point and order
GENERIC = ("break CheckForSerializableConflictIn\nignore 1 2\nbreak ReadBufferExtended\ndisable 2\n"
           "commands 1\n  silent\n  enable 2\n  disable 1\n  continue\nend")
CONTROL = ("before check", "break index_insert\nignore 1 1", 1)
HOLDS = {  # engine: [(name, gdb breakpoints, number of the breakpoint that holds)]
    "hnsw": [("hnswinsert", "break hnswinsert", 1), ("generic", GENERIC, 2), CONTROL],
    "hnsw_part": [("hnswinsert", "break hnswinsert", 1)],
    "ivfflat": [("generic", GENERIC, 2), CONTROL],
    "vchordrq": [("generic", GENERIC, 2), CONTROL],
    "calipers": [("aminsert", None, 1), ("own check", "break CheckForSerializableConflictIn\nignore 1 2", 1)],
}


def calipers_aminsert():
    """The symbol of pg_calipers's aminsert (a Rust name, mangled) in the installed library."""
    so = Path(os.environ.get("VECBENCH_PG", "")) / "18.7" / "lib" / "postgresql" / "pg_calipers.so"
    names = [l.split()[-1] for l in subprocess.run(["nm", str(so)], capture_output=True, text=True).stdout.splitlines()]
    return next(n for n in names if n.endswith("9pg_calipers2am8aminsert"))


def tx(engine):
    c = Z.connect(autocommit=False)
    c.execute("SET default_transaction_isolation = 'serializable'")
    Z.settings(c, engine)
    c.commit()
    return c


def insert(c, j, k):
    c.execute("INSERT INTO s (id, tenant, embedding, src) VALUES (%s, %s, %s, %s)", (20_000_000 + 10 * j + k, Z.tenant_of(j), HalfVector(Z.ds.base[j]), j))


def trial(engine, breaks, hold_no, j, t2_while_held, d):
    for f in ("HIT", "GO", "READY", "gdb.out"):
        (d / f).unlink(missing_ok=True)
    c1, c2 = tx(engine), tx(engine)
    q, t = HalfVector(Z.ds.base[j]), Z.tenant_of(j)
    d1 = Z.near(c1.cursor(), q, t)
    assert d1 is None or d1 >= Z.EPS
    pid = c1.execute("SELECT pg_backend_pid()").fetchone()[0]
    (d / "cmd.gdb").write_text(f"set pagination off\nset breakpoint pending on\n{breaks}\ncommands {hold_no}\n"
                               f"  bt 8\n  shell touch {d}/HIT\n  shell while [ ! -f {d}/GO ]; do sleep 0.05; done\n"
                               f"  delete\n  detach\n  quit\nend\nshell touch {d}/READY\ncontinue\n")
    g = subprocess.Popen(["gdb", "-q", "-batch", "-p", str(pid), "-x", str(d / "cmd.gdb")], stdout=open(d / "gdb.out", "w"), stderr=subprocess.STDOUT)
    try:
        for _ in range(600):
            if (d / "READY").exists():
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("gdb did not attach: " + (d / "gdb.out").read_text()[-400:])
        time.sleep(0.3)
        r1 = {}
        th = threading.Thread(target=lambda: r1.update(done=insert(c1, j, 1)))
        th.start()
        for _ in range(600):
            if (d / "HIT").exists():
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("the breakpoint was not hit: " + (d / "gdb.out").read_text()[-400:])
        out = {}
        try:
            d2 = Z.near(c2.cursor(), q, t)
            out["t2_saw"] = d2 is not None and d2 < Z.EPS
            if t2_while_held and not out["t2_saw"]:
                insert(c2, j, 2)
        except psycopg.errors.SerializationFailure:
            c2.rollback()
            out["t2"] = "40001"
    finally:
        (d / "GO").touch()
        try:
            g.wait(timeout=60)
        except subprocess.TimeoutExpired:
            g.terminate()
            g.wait()
    th.join()
    frames = [m.group(1)[:70] for m in re.finditer(r"^#\d+\s+(?:0x[0-9a-f]+ in )?(\S+)", (d / "gdb.out").read_text(), re.M)]
    out["frames"] = ">".join(frames[:8]) or "-"
    try:
        if "t2" not in out and not t2_while_held and not out["t2_saw"]:
            insert(c2, j, 2)
    except psycopg.errors.SerializationFailure:
        c2.rollback()
        out["t2"] = "40001"
    for k, c in ((1, c1), (2, c2)):
        if f"t{k}" not in out:
            try:
                c.commit()
                out[f"t{k}"] = "commit"
            except psycopg.errors.SerializationFailure:
                c.rollback()
                out[f"t{k}"] = "40001"
        c.close()
    with Z.connect() as c:
        out["rows"] = c.execute("SELECT count(*) FROM s WHERE src = %s", (j,)).fetchone()[0]
    return out


def main():
    Z.setup()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            os.chmod(d, 0o755)
            for engine in Z.ENGINES:
                Z.load(engine)
                Z.index(engine)
                j = Z.ROWS
                with Z.connect() as c:
                    Z.settings(c, engine)
                    q = HalfVector(Z.ds.base[j])
                    plan = [r[0] for r in c.execute("EXPLAIN " + Z.SQL_D, (q, Z.tenant_of(j), q) if Z.TENANTS else (q, q)).fetchall()]
                    versions = ";".join(f"{n}:{v}" for n, v in c.execute("SELECT extname, extversion FROM pg_extension WHERE extname <> 'plpgsql' ORDER BY 1").fetchall())
                scan = re.sub(r"\s*\(cost.*", "", plan[1].strip().lstrip("-> ").strip()) if len(plan) > 1 else plan[0]
                print(f"{engine}: {scan}", flush=True)
                for name, breaks, hold_no in HOLDS[engine]:
                    breaks = breaks or f"break {calipers_aminsert()}"
                    for while_held in (False, True):
                        res = []
                        for _ in range(TRIALS):
                            res.append(trial(engine, breaks, hold_no, j, while_held, d))
                            j += 1
                        order = "T2 inserts while T1 is held" if while_held else "T2 inserts after T1 goes on"
                        both = sum(r["t1"] == "commit" and r["t2"] == "commit" and r["rows"] > 1 for r in res)
                        log("ssi_hold", Z.W.DS, build=os.environ.get("RUN_LABEL", Z.W.LABEL), engine=engine, versions=versions, rows=Z.ROWS, tenants=Z.TENANTS, scan=scan.replace(" ", "_"),
                            hold=name.replace(" ", "_"), order=order.replace(" ", "_"), trials=len(res), t2_saw=sum(r["t2_saw"] for r in res),
                            both_committed=both, frames=res[0]["frames"], outcomes=";".join(f"{r['t1']}/{r['t2']}/rows{r['rows']}" for r in res))
    finally:
        Z.W.pg("pg_ctl", "-D", Z.DIR, "-m", "fast", "-w", "stop", check=False)


if __name__ == "__main__":
    main()
