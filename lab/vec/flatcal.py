"""Flat spectrum, calibrated (round 15, JOURNAL P126).

On the half-whitened Cohere set (cohere-500k-half) the built-in recall table missed one target:
calipers.recall = 0.95 found 0.944 on queries 0 to 199. That table is measured on the index's own rows. The
README's answer is calipers_calibrate on a sample of real queries. This script runs it on a set's queries 200
to 699 (500 queries that the timed run does not use) and stores the result in the table's calipers index (the
index pgbench.py builds and names). pgbench.py then times queries 0 to 199 at calipers.recall 0.9, 0.95 and 0.99
against the stored table (flatcal.sh).

Each list count's stored share is logged ("pg_calibrate"). With --reset the index goes back to the built-in
table (calipers_calibrate with an empty array). Nothing here is timed.

    python -I lab/vec/flatcal.py DATASET [--reset]   (pg-fold running, the set loaded, its calipers index built)
"""
import argparse, sys, time
from pathlib import Path

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset, log
import pgbench

SAMPLE = (200, 700)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    pgbench.TYPE, pgbench.COLUMNS, pgbench.PLAIN, pgbench.LISTS = "vector", False, False, 0
    ix = pgbench.index_name(ds, "calipers")
    with psycopg.connect(pgbench.DSN, autocommit=True) as c:
        register_vector(c)  # (else psycopg cannot send Vector values: the run of 2026-12-14 failed so)
        if not c.execute("SELECT 1 FROM pg_class WHERE relname = %s", (ix,)).fetchone():
            sys.exit(f"{ix} does not exist: run pgbench.py run {a.dataset} calipers first")
        if a.reset:
            c.execute(f"SELECT calipers_calibrate('{ix}', '{{}}'::vector[])")
            print(f"{ix}: built-in table again")
            return
        lo, hi = SAMPLE
        if ds.queries.shape[0] < hi:
            sys.exit(f"{a.dataset} has {ds.queries.shape[0]} queries, fewer than {hi}")
        t = time.perf_counter()
        rows = c.execute(f"SELECT lists, recall FROM calipers_calibrate('{ix}', %s::vector[])",
                         ([Vector(v) for v in ds.queries[lo:hi]],)).fetchall()
        seconds = time.perf_counter() - t
    for lists, share in rows:
        log("pg_calibrate", ds.name, engine="calipers", sample=f"q{lo}-{hi - 1}", lists=lists, stored=f"{share:.4f}")
    print(f"{ix}: calibrated on queries {lo}-{hi - 1} in {seconds:.1f} s:",
          " ".join(f"{lists}:{share:.4f}" for lists, share in rows))


if __name__ == "__main__":
    main()
