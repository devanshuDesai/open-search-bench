"""pg_calipers beside pg_bitbm25 on one table: 200,000 rows of Cohere vectors with made-up text (lab/vec/hybrid.py's words). The keyword half, the
vector half, the two fused by rank in one statement, and the 10 nearest among the rows with a word: sorted by Postgres, and with the matching ids as the
vector index's filter (`id = ANY (ARRAY(...))`, for which the index covers id).

    both.py DSN        a server with vector, pg_calipers and pg_bitbm25 installed, on loopback; makes the table `t`, drops one of that name"""
import sys, time
from pathlib import Path
import numpy as np, psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector
sys.path.insert(0, str(Path(__file__).parent)); import hybrid as H

N, D, DATA = 200_000, 768, Path(__file__).resolve().parents[2] / "data/vec/cohere-1m"
base, qs = (np.memmap(DATA / f, np.float32, "r").reshape(-1, D) for f in ("base.f32", "queries.f32"))
c = psycopg.connect(sys.argv[1], autocommit=True, prepare_threshold=0)
for x in ("vector", "pg_calipers", "pg_bitbm25"): c.execute(f"CREATE EXTENSION IF NOT EXISTS {x}")
register_vector(c); c.execute("SET jit = off")
c.execute("DROP TABLE IF EXISTS t"); c.execute("CREATE TABLE t (id int PRIMARY KEY, tenant int, body text, emb halfvec(768) STORAGE EXTERNAL)")
words, p = H.vocab(); t0 = time.time()
with c.cursor().copy("COPY t FROM STDIN WITH (FORMAT BINARY)") as cp:
    cp.set_types(["int4", "int4", "text", "halfvec"])
    for lo, texts in H.texts(N, words, p):
        for i, x in enumerate(texts): cp.write_row((lo + i, (lo + i) % 1000, x, HalfVector(base[lo + i])))
print(f"load {time.time() - t0:.1f} s", flush=True)
for name, sql in (("keyword", "USING bitbm25 (body) WITH (tokenizer = 'whitespace')"), ("vector", "USING calipers (emb halfvec_cosine_ops, tenant, id)")):
    t0 = time.time(); c.execute(f"CREATE INDEX t_{name} ON t {sql}")
    print(f"{name} index: {time.time() - t0:.1f} s, {c.execute(f'SELECT pg_relation_size(%s) / 1e6', (f't_{name}',)).fetchone()[0]:.0f} MB", flush=True)
c.execute("VACUUM ANALYZE t")

def ms(sql, args):
    """The median and the 95th percentile of three passes over `args`, after a warm-up, and the last pass's rows."""
    for a in args[:20]: c.execute(sql, a).fetchall()
    t = []
    for _ in range(3):
        rows = []
        for a in args:
            s = time.perf_counter(); r = c.execute(sql, a).fetchall(); t.append((time.perf_counter() - s) * 1e3); rows.append([x[0] for x in r])
    return f"{np.median(t):6.2f} ms (p95 {np.percentile(t, 95):.2f})", rows

v = [HalfVector(x) for x in qs[:200]]; kw = [" OR ".join(q) for q in H.queries(300, words, p)][:200]
c.execute("SET calipers.recall = 0.99")
print("keyword, top 20   ", ms("SELECT id, bitbm25.score(ctid) AS s FROM t WHERE body ==> %s ORDER BY s DESC LIMIT 20", [(k,) for k in kw])[0])
print("vector, top 20    ", ms("SELECT id FROM t ORDER BY emb <=> %s LIMIT 20", [(x,) for x in v])[0])
print("both, fused       ", ms("""WITH kw AS (SELECT id, row_number() OVER (ORDER BY s DESC) r FROM (SELECT id, bitbm25.score(ctid) AS s FROM t WHERE body ==> %s ORDER BY s DESC LIMIT 20) a),
 ve AS (SELECT id, row_number() OVER (ORDER BY d) r FROM (SELECT id, emb <=> %s AS d FROM t ORDER BY emb <=> %s LIMIT 20) b)
 SELECT id, sum(1.0 / (60 + r)) f FROM (SELECT * FROM kw UNION ALL SELECT * FROM ve) u GROUP BY id ORDER BY f DESC, id LIMIT 10""", [(k, x, x) for k, x in zip(kw, v)])[0], flush=True)
c.execute("RESET calipers.recall"); df = H.texts.df
for share in (0.0001, 0.001, 0.01, 0.1):
    i = int(np.argmin(np.abs(df - share * N))); args = [(words[i], x) for x in v[:50]]
    a, ra = ms("SELECT id FROM t WHERE body ==> %s ORDER BY emb <=> %s LIMIT 10", args)
    b, rb = ms("SELECT id FROM t WHERE id = ANY (ARRAY(SELECT id FROM t WHERE body ==> %s)) ORDER BY emb <=> %s LIMIT 10", args)
    k, _ = ms("SELECT count(*) FROM (SELECT id FROM t WHERE body ==> %s OFFSET 0) x", [(words[i],)] * 20)
    print(f"among {df[i]:6d} rows   sorted {a}   ids as the filter {b}   same rows {ra == rb}   the keyword search alone {k}", flush=True)
