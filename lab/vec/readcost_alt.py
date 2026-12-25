"""Alternates the two read-check indexes many times at one setting: 1,000 queries a run, ABBA x 5.

Each run stops unless its plan reads the index under test (the table can have other calipers indexes,
such as pgbench.py's cohere_1m_calipers, which the planner may choose instead: runs before this check
was added are not valid)."""
import sys, time
import numpy as np, psycopg
from pgvector.psycopg import register_vector
sys.path.insert(0, "/home/user/open-search-bench/lab/vec")
import pgbench
from common import Dataset, log
ds = Dataset("cohere-1m")
Q = ds.queries[:1000]
sql = "SELECT id FROM cohere_1m ORDER BY embedding <=> %s LIMIT 10"
for label, settings in (("probes=64", ["SET LOCAL calipers.probes = 64"]), ("recall=0.95", ["SET LOCAL calipers.probes = 0", "SET LOCAL calipers.recall = 0.95"])):
    with psycopg.connect(pgbench.DSN, autocommit=True) as c:
        register_vector(c)
        for n, own in enumerate(["rc0", "rc1", "rc1", "rc0"] * 5):
            other = "rc1" if own == "rc0" else "rc0"
            with c.transaction(force_rollback=True):
                c.execute(f"DROP INDEX cohere_1m_calipers_{other}")
                c.execute("DROP INDEX IF EXISTS cohere_1m_calipers")  # (pgbench.py's index; rolled back with the rest)
                c.execute(f"SELECT calipers_prewarm('cohere_1m_calipers_{own}'::regclass)")
                c.execute("SET LOCAL enable_seqscan = off")
                for s in settings:
                    c.execute(s)
                pgbench.planned(c, sql, Q[0], f"cohere_1m_calipers_{own}")
                cur = c.cursor(binary=True)
                for q in Q[:100]:
                    cur.execute(sql, (q,), prepare=True).fetchall()
                ms = np.empty(len(Q))
                for i, q in enumerate(Q):
                    t = time.perf_counter()
                    cur.execute(sql, (q,), prepare=True).fetchall()
                    ms[i] = (time.perf_counter() - t) * 1e3
                log("readcost_alt", ds.name, index=own, run=n, setting=label, ms_median=f"{np.median(ms):.3f}", ms_mean=f"{ms.mean():.3f}", nq=len(Q), plan="checked")
