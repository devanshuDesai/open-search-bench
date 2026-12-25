"""Query shapes beside the narrow filters, for one pg_calipers library against another on one index (JOURNAL P161).

One line a shape: server CPU a query (ms), the median latency (ms) and queries a second of two passes, and a sum of the ids,
which also go to OUT-N.ids. Then single-row inserts into an index of 50,000 rows. It needs cohere_1m with its index
cohere_1m_calipers, srvonly.py's prep, and the server on cores 0 to 2. Run it for each library in turn: install, start,
warm up, run, stop. A backend that ends late adds its whole CPU time to the next shape's pass: look at both passes.

    VECBENCH_PG=DIR python lab/vec/shapes.py NAME OUT"""
import hashlib, os, sys, time
import numpy as np, psycopg, pgbench
from pgvector.psycopg import register_vector
from common import Dataset
from srvonly import DIR, NQ, PGCLIENT, taskset
name, out = sys.argv[1:3]; ds = Dataset("cohere-1m"); t = pgbench.table(ds)
pid = int(open(os.environ["VECBENCH_PG"] + "/data-18/postmaster.pid").readline()); D = "embedding <=> $1"
Q = lambda n, w="": f"SELECT id FROM {t} {w} ORDER BY {D} LIMIT {n}"
SH = [("exact, no filter, LIMIT 10", Q(10), "SET calipers.probes = 0", 1, 100), ("512 lists, LIMIT 100", Q(100), "SET calipers.probes = 512", 8, NQ), ("1,024 lists, LIMIT 1000", Q(1000), "SET calipers.probes = 1024", 8, 200),
      ("1 in 10, 1,024 lists", Q(10, "WHERE id % 10 = 3"), "SET calipers.probes = 1024", 8, NQ), ("512 lists, distance shown", f"SELECT id FROM (SELECT id, {D} AS d FROM {t} ORDER BY {D} LIMIT 10) s WHERE d >= 0", "SET calipers.probes = 512", 8, NQ),
      ("filter not in the index, recall 0.95", Q(10, "WHERE id % 7 = 3"), "SET calipers.recall = 0.95", 8, NQ), ("1 in 1,000, LIMIT 100", Q(100, "WHERE id % 1000 = 3"), "SET calipers.probes = 0", 8, NQ),
      ("no filter, 512 lists, offset 50", Q(10) + " OFFSET 50", "SET calipers.probes = 512", 8, NQ), ("ties", f"SELECT id FROM {t} ORDER BY {D} FETCH FIRST 10 ROWS WITH TIES", "SET calipers.probes = 512", 8, NQ)]
for i, (s, sql, setting, cl, nq) in enumerate(SH):
    f = f"{out}-{i}.ids"; r = [taskset([PGCLIENT, pgbench.DSN, DIR / "q.f32", ds.d, nq, cl, sql, f, "SET enable_seqscan = off", setting], pid) for _ in range(2)]
    print("\t".join([name, s, "/".join(m["srv_cpu_ms"] for m in r), "/".join(m["ms_median"] for m in r), "/".join(m["qps"] for m in r), hashlib.md5(open(f, "rb").read()).hexdigest()[:8]]), flush=True)
with psycopg.connect(pgbench.DSN, client_encoding="utf8", autocommit=True) as c:
    register_vector(c); c.execute("DROP TABLE IF EXISTS tins; CREATE TABLE tins AS SELECT id, embedding FROM cohere_1m WHERE id < 50000")
    t0 = time.time(); c.execute("CREATE INDEX tins_ix ON tins USING calipers (embedding vector_cosine_ops)"); b = time.time() - t0
    rows = [(10**7 + i, v) for i, v in enumerate(np.memmap(DIR / "q.f32", np.float32, "r").reshape(-1, ds.d)[:500])] * 6
    t0 = time.time()
    for r in rows: c.execute("INSERT INTO tins VALUES (%s, %s)", r)
    print(f"{name}\tinserts\tbuild of 50,000 rows {b:.2f} s, {len(rows) / (time.time() - t0):.0f} single-row inserts a second", flush=True); c.execute("DROP TABLE tins")
