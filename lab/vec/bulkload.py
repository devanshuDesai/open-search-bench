"""Bulk loads into a built index, engines in turn: M rows by COPY (binary), M by one
INSERT ... SELECT from a staging table, and M by INSERT ... VALUES of 100 rows a statement, into a
table of the first 800k rows of Cohere 1M (writes.py's cluster) with its index built. After each
calipers load, Q queries by the index against a sequential scan: the same 10 rows (calipers's default
search is exact). One row to results/log.tsv for each engine and turn.

    python lab/vec/bulkload.py [engine ...]          (default: calipers vchordrq)

TURNS (2), M (50,000) and Q (20) from the environment; BULK_REUSE=1 starts writes.py's cluster as
it is (table base kept) instead of making it again.
"""
import os, sys, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent))
import writes as W
from common import log
from pgvector import HalfVector

M = int(os.environ.get("M", "50000"))
Q = int(os.environ.get("Q", "20"))
TURNS = int(os.environ.get("TURNS", "2"))
ds = W.Dataset(W.DS)
d = ds.d
ROW = np.dtype([("n", ">i2"), ("l1", ">i4"), ("id", ">i4"), ("l2", ">i4"), ("dim", ">i2"), ("z", ">i2"), ("v", ">f2", d)])


def copy_bytes(lo, hi):
    x = ds.base[lo:hi]
    buf = np.empty(len(x), dtype=ROW)
    buf["n"], buf["l1"], buf["id"], buf["l2"], buf["dim"], buf["z"], buf["v"] = 2, 4, np.arange(lo, hi), 4 + 2 * d, d, 0, x
    return b"PGCOPY\n\xff\r\n\x00" + bytes(8) + buf.tobytes() + b"\xff\xff"


def run(engine, turn):
    using, settings, _ = W.ENGINES[engine]
    with W.connect() as c:
        c.execute("DROP TABLE IF EXISTS w")
        c.execute("DROP TABLE IF EXISTS staging")
        c.execute(f"CREATE TABLE w (id int, embedding halfvec({d}))")
        c.execute("INSERT INTO w SELECT * FROM base")
        c.execute(f"CREATE UNLOGGED TABLE staging (id int, embedding halfvec({d}))")
        with c.cursor().copy("COPY staging (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.write(copy_bytes(W.BASE + M, W.BASE + 2 * M))
        c.execute("ALTER TABLE w SET (autovacuum_enabled = off)")
        c.execute("VACUUM ANALYZE w")
        c.execute("VACUUM ANALYZE staging")
        c.execute(f"CREATE INDEX w_ix ON w USING {using}")
        c.execute("CHECKPOINT")
    data = copy_bytes(W.BASE, W.BASE + M)
    with W.connect() as c:
        for s in settings:
            c.execute(s)
        t = time.perf_counter()
        with c.cursor().copy("COPY w (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.write(data)
        copy_s = time.perf_counter() - t
        t = time.perf_counter()
        c.execute("INSERT INTO w SELECT * FROM staging")
        select_s = time.perf_counter() - t
        cur = c.cursor(binary=True)
        values = ",".join(["(%s, %s)"] * 100)
        lo = W.BASE + 2 * M
        t = time.perf_counter()
        for s in range(lo, lo + M, 100):
            args = []
            for i in range(s, s + 100):
                args += [i, HalfVector(ds.base[i])]
            cur.execute(f"INSERT INTO w (id, embedding) VALUES {values}", args)
        values_s = time.perf_counter() - t
        differ = None
        if engine == "calipers":
            differ = 0
            for k in range(Q):
                q = HalfVector(ds.base[W.BASE + k * (3 * M // Q)] + np.float16(0.01))
                c.execute("SET enable_seqscan = off")
                a = [r[0] for r in cur.execute("SELECT id FROM w ORDER BY embedding <=> %s LIMIT 10", (q,)).fetchall()]
                c.execute("SET enable_seqscan = on")
                c.execute("SET enable_indexscan = off")
                b = [r[0] for r in cur.execute("SELECT id FROM w ORDER BY embedding <=> %s LIMIT 10", (q,)).fetchall()]
                c.execute("SET enable_indexscan = on")
                differ += a != b
        c.execute("DROP TABLE w")
        c.execute("DROP TABLE staging")
    fields = dict(engine=engine, build=W.LABEL, base_rows=W.BASE, rows=M, turn=turn, copy_ms_per_row=f"{copy_s / M * 1e3:.3f}",
                  insert_select_ms_per_row=f"{select_s / M * 1e3:.3f}", values100_ms_per_row=f"{values_s / M * 1e3:.3f}")
    if differ is not None:
        fields["queries_differing_from_seqscan"] = f"{differ}/{Q}"
    log("bulkload", W.DS, **fields)


if os.environ.get("BULK_REUSE") and W.DIR.exists():
    W.pg("pg_ctl", "-D", W.DIR, "-l", W.DIR / "log", "-w", "start")
else:
    W.setup(ds)
try:
    for turn in range(TURNS):
        for engine in sys.argv[1:] or ["calipers", "vchordrq"]:
            run(engine, turn)
finally:
    W.pg("pg_ctl", "-D", W.DIR, "-m", "fast", "stop", check=False)
