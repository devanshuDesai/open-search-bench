"""pg_calipers under Citus: plans, exact answers, settings, one tenant, a shard moved under searches and writes, a dead worker."""
import sys, threading, time
import numpy as np, psycopg
N, D, K = 100_000, 768, 10
rng = np.random.default_rng(3)
con = lambda port=6000: psycopg.connect(host="127.0.0.1", port=port, user="postgres", autocommit=True, prepare_threshold=None)
c = con()
one = lambda s, *a: c.execute(s, *a).fetchone()[0]
lit = lambda v: "'[" + ",".join(f"{x:.5g}" for x in v) + "]'"
def rows(ids, x):
    r = np.empty(len(ids), dtype=[("n", ">i2"), ("l1", ">i4"), ("id", ">i8"), ("l3", ">i4"), ("t", ">i4"), ("l2", ">i4"), ("d", ">i2"), ("u", ">i2"), ("v", ">f2", (D,))])
    r["n"], r["l1"], r["id"], r["l3"], r["t"], r["l2"], r["d"], r["u"], r["v"] = 3, 8, ids, 4, ids % 50, 4 + 2 * D, D, 0, x
    return r.tobytes()
# groups of rows around 2,000 centers in 60 strong directions, with small noise in all
basis = np.linalg.qr(rng.normal(size=(D, 60)))[0].T
cent = rng.normal(size=(2000, 60)) * (np.arange(1, 61) ** -0.4)
make = lambda n: ((cent[rng.integers(0, 2000, n)] + 0.45 * rng.normal(size=(n, 60)) * (np.arange(1, 61) ** -0.4)) @ basis + 0.02 * rng.normal(size=(n, D))).astype(np.float32)
base, q = make(N), make(200)
half = base.astype(np.float16).astype(np.float32); half /= np.linalg.norm(half, axis=1, keepdims=True)
qn = q / np.linalg.norm(q, axis=1, keepdims=True)
truth = np.argsort(-(qn @ half.T), 1)[:, :K]
c.execute("DROP TABLE IF EXISTS items, tenants_items")
c.execute("SET citus.shard_replication_factor = 1; SET citus.shard_count = 16")
c.execute(f"CREATE TABLE items (id bigint PRIMARY KEY, tenant int, embedding halfvec({D}))")
c.execute("SELECT create_distributed_table('items', 'id')")
c.execute(f"CREATE TABLE tenants_items (id bigint, tenant int, embedding halfvec({D}), PRIMARY KEY (tenant, id))")
c.execute("SELECT create_distributed_table('tenants_items', 'tenant', colocate_with => 'none')")
t = time.time()
for tab in ("items", "tenants_items"):
    with c.cursor().copy(f"COPY {tab} FROM STDIN WITH (FORMAT BINARY)") as cp:
        cp.write(b"PGCOPY\n\xff\r\n\0" + b"\0" * 8)
        for i in range(0, N, 10_000): cp.write(rows(np.arange(i, i + 10_000), base[i:i + 10_000]))
        cp.write(b"\xff\xff")
print(f"load {time.time() - t:.0f} s"); t = time.time()
c.execute("CREATE INDEX items_v ON items USING calipers (embedding halfvec_cosine_ops)")
c.execute("CREATE INDEX tenants_v ON tenants_items USING calipers (embedding halfvec_cosine_ops, tenant)")
c.execute("VACUUM ANALYZE items"); c.execute("VACUUM ANALYZE tenants_items")
print(f"two calipers indexes on 16 shards each: {time.time() - t:.0f} s")
sql = lambda v: f"SELECT id, embedding <=> {lit(v)} AS d FROM items ORDER BY d, id LIMIT {K}"
sql1 = lambda v: f"SELECT id FROM items ORDER BY embedding <=> {lit(v)} LIMIT {K}"
print("PLAN", "\n".join(r[0][:150] for r in c.execute("EXPLAIN (VERBOSE, COSTS OFF) " + sql1(q[0])).fetchall() if "Query:" not in r[0]))
def run(name, f, n=200):
    ms, hit = [], []
    for p in range(2):
        ms, hit = [], []
        for i in range(n):
            t = time.perf_counter(); r = c.execute(f(q[i])).fetchall(); ms.append((time.perf_counter() - t) * 1e3)
            hit.append(len({x[0] for x in r} & set(truth[i].tolist())) / K)
    print(f"{name}: recall {np.mean(hit):.4f}, median {np.median(ms):.2f} ms, p95 {np.percentile(ms, 95):.2f}", flush=True)
run("exact, default", sql1)
c.execute("SET calipers.recall = 0.95"); run("SET calipers.recall = 0.95 on the coordinator only", sql1)
print("on a worker the setting is", c.execute("SELECT * FROM run_command_on_workers('SHOW calipers.recall')").fetchall()[0][3])
c.execute("SET citus.propagate_set_commands = 'local'")
def local(v): return sql1(v)
hits, ms = [], []
for i in range(200):
    with c.transaction():
        c.execute("SET LOCAL calipers.recall = 0.95")
        t = time.perf_counter(); r = c.execute(sql1(q[i])).fetchall(); ms.append((time.perf_counter() - t) * 1e3)
    hits.append(len({x[0] for x in r} & set(truth[i].tolist())) / K)
print(f"SET LOCAL with propagation: recall {np.mean(hits):.4f}, median {np.median(ms):.2f} ms")
c.execute("RESET calipers.recall"); 
# one tenant: a single shard
ten = lambda v, k: f"SELECT id FROM tenants_items WHERE tenant = {k} ORDER BY embedding <=> {lit(v)} LIMIT {K}"
print("TENANT PLAN", "\n".join(r[0][:150] for r in c.execute("EXPLAIN (COSTS OFF) " + ten(q[0], 7)).fetchall()))
bad, ms = 0, []
for i in range(200):
    k = i % 50; ids = np.arange(k, N, 50)
    want = set(ids[np.argsort(-(half[ids] @ qn[i]))[:K]].tolist())
    t = time.perf_counter(); r = c.execute(ten(q[i], k)).fetchall(); ms.append((time.perf_counter() - t) * 1e3)
    bad += {x[0] for x in r} != want
print(f"one tenant of 2,000 rows, exact: {bad} of 200 differ, median {np.median(ms):.2f} ms, p95 {np.percentile(ms, 95):.2f}")
