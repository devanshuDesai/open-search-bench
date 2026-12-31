"""Rows on shards by topic, under Citus: a search names the topics near its vector, and Citus asks only their shards."""
import time, numpy as np, psycopg
D, K, S, CELLS = 768, 10, 16, 256
c = psycopg.connect(host="127.0.0.1", port=6000, user="postgres", autocommit=True, prepare_threshold=None)
rng = np.random.default_rng(5); lit = lambda v: "'[" + ",".join(f"{x:.5g}" for x in v) + "]'"
base = np.array([np.fromstring(r[0][1:-1], sep=",", dtype=np.float32) for r in c.execute("SELECT embedding::text FROM items WHERE id < 100000 ORDER BY id")]); N = len(base)
unit = base / np.linalg.norm(base, axis=1, keepdims=True)
q = base[rng.integers(0, N, 200)] + 0.05 * rng.normal(size=(200, D)).astype(np.float32); qn = q / np.linalg.norm(q, axis=1, keepdims=True)
truth = [set(np.argsort(-s)[:K].tolist()) for s in qn @ unit.T]
def km(x, k, r=10):
    m = x[rng.choice(len(x), k, replace=False)].copy()
    for _ in range(r):
        a = np.argmax(x @ m.T, 1); s = np.zeros_like(m); np.add.at(s, a, x); n = np.linalg.norm(s, axis=1, keepdims=True); m = np.where(n > 0, s / np.maximum(n, 1e-9), m)
    return m
cells = km(unit[:20000], CELLS); cell = np.argmax(unit @ cells.T, 1); size = np.bincount(cell, minlength=CELLS)
g = km(cells, S); sim = cells @ g.T; of, load = np.zeros(CELLS, int), np.zeros(S)
for i in np.argsort(-sim.max(1)):
    for j in np.argsort(-sim[i]):
        if load[j] + size[i] <= 1.15 * N / S or j == np.argsort(-sim[i])[-1]: of[i] = j; load[j] += size[i]; break
c.execute("DROP TABLE IF EXISTS docs, centers CASCADE"); c.execute("SET citus.shard_count = 16; SET citus.shard_replication_factor = 1")
c.execute(f"CREATE TABLE docs (topic int, id bigint, embedding halfvec({D}), PRIMARY KEY (topic, id))"); c.execute("SELECT create_distributed_table('docs', 'topic', colocate_with => 'none')")
# a topic number for each shard, so that no two topics share one
num, seen = [], set()
for t in range(1000):
    s = c.execute("SELECT get_shard_id_for_distribution_column('docs', %s)", (t,)).fetchone()[0]
    if s not in seen: seen.add(s); num.append(t)
print("topics", len(num), "rows a shard", int(load.min()), "to", int(load.max()))
c.execute(f"CREATE TABLE centers (center halfvec({D}), topic int)")
with c.cursor().copy("COPY centers FROM STDIN") as cp:
    for i in range(CELLS): cp.write_row((lit(cells[i])[1:-1], num[of[i]]))
with c.cursor().copy("COPY docs FROM STDIN") as cp:
    for i in range(N): cp.write_row((num[of[cell[i]]], i, lit(base[i])[1:-1]))
c.execute("CREATE INDEX docs_v ON docs USING calipers (embedding halfvec_cosine_ops)"); c.execute("VACUUM ANALYZE docs")
def ask(v, m):
    near = [r[0] for r in c.execute(f"SELECT DISTINCT topic FROM (SELECT topic FROM centers ORDER BY center <=> {lit(v)} LIMIT {m}) s").fetchall()]
    return near, f"SELECT id FROM docs WHERE topic IN ({','.join(map(str, near))}) ORDER BY embedding <=> {lit(v)} LIMIT {K}"
print("PLAN", [r[0].strip()[:90] for r in c.execute("EXPLAIN (COSTS OFF) " + ask(q[0], 8)[1]).fetchall() if any(w in r[0] for w in ("Task Count", "Scan using", "Filter"))])
for m in (0, 1, 4, 8, 16, 32, 64):
    ms, hit, asked = [], [], []
    for p in range(2):
        ms, hit, asked = [], [], []
        for i in range(200):
            t = time.perf_counter()
            near, s = ask(q[i], m) if m else (num, f"SELECT id FROM docs ORDER BY embedding <=> {lit(q[i])} LIMIT {K}")
            r = c.execute(s).fetchall(); ms.append((time.perf_counter() - t) * 1e3); hit.append(len({x[0] for x in r} & truth[i]) / K); asked.append(len(near))
    print(f"nearest {m or 'all'} centers: {np.mean(asked):.1f} shards asked, recall {np.mean(hit):.4f}, median {np.median(ms):.2f} ms, p95 {np.percentile(ms, 95):.2f}", flush=True)
