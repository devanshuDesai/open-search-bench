"""Server CPU a query under 1 in 1,000 and 1 in 10,000 (JOURNAL P156): one calipers index that covers the filter columns, against a partial
index of that tenant alone, in turn, four times. Cohere 1M in the table cohere_1m (vectors in TOAST), one client, LIMIT 10, exact searches.
PGPORT names the server (loopback)."""
import os, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector
q = np.fromfile(Path(__file__).resolve().parents[2] / "data/vec/cohere-1m/queries.f32", np.float32).reshape(-1, 768)[:500]
c = psycopg.connect(f"host=127.0.0.1 port={os.environ.get('PGPORT', '28900')} user=bench dbname=postgres client_encoding=utf8", autocommit=True, prepare_threshold=0); register_vector(c)
c.execute("SET max_parallel_workers_per_gather = 0"); pid = c.info.backend_pid; HZ = os.sysconf("SC_CLK_TCK")
cpu = lambda: sum(int(x) for x in open(f"/proc/{pid}/schedstat").read().split()[:1]) / 1e6
for m in (1000, 10000):
    c.execute(f"DROP INDEX IF EXISTS one_tenant"); t = time.time()
    c.execute(f"CREATE INDEX one_tenant ON cohere_1m USING calipers (embedding vector_cosine_ops) WHERE id % {m} = 7"); took = time.time() - t
    sql = f"SELECT id FROM cohere_1m WHERE id %% {m} = 7 ORDER BY embedding <=> %s LIMIT 10"
    res = {}
    for r in range(4):
        for ix, hide in (("covered filter", "one_tenant,cohere_1m_calipers_nc"), ("one tenant's index", "cohere_1m_calipers,cohere_1m_calipers_nc")):
            c.execute("SELECT set_config('calipers.hide_indexes', %s, false)", (hide,)); c.execute("DEALLOCATE ALL")
            for x in q[:60]: c.execute(sql, (Vector(x),)).fetchall()
            a, t, ids = cpu(), [], []
            for x in q:
                s = time.perf_counter(); ids.append([y[0] for y in c.execute(sql, (Vector(x),)).fetchall()]); t.append(time.perf_counter() - s)
            res.setdefault(ix, []).append(((cpu() - a) / len(q), np.median(t) * 1e3)); res[ix + "/ids"] = ids
    print(f"1 in {m}: built in {took:.1f} s, size {c.execute('SELECT pg_size_pretty(pg_relation_size(%s::regclass))', ('one_tenant',)).fetchone()[0]}; same rows: {res['covered filter/ids'] == res[chr(111)+'ne tenant' + chr(39) + 's index/ids']}")
    for ix in ("covered filter", "one tenant's index"): print("  ", ix, "CPU ms:", " ".join(f"{x[0]:.3f}" for x in res[ix]), " median ms:", " ".join(f"{x[1]:.2f}" for x in res[ix]), flush=True)
c.execute("DROP INDEX one_tenant")
