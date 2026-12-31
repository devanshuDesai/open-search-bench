"""Move shards between workers, then drain one worker, while searches (exact) and writes go on; then check every row and every index."""
import threading, time
import numpy as np, psycopg
D, K = 768, 10
con = lambda port=6000: psycopg.connect(host="127.0.0.1", port=port, user="postgres", autocommit=True, prepare_threshold=None)
c = con(); one = lambda s: c.execute(s).fetchone()[0]
rng = np.random.default_rng(3)
lit = lambda v: "'[" + ",".join(f"{x:.5g}" for x in v) + "]'"
got = c.execute("SELECT id, embedding::text FROM items WHERE id < 100000 ORDER BY id").fetchall()
base = np.array([np.fromstring(r[1][1:-1], sep=",", dtype=np.float32) for r in got]); unit = base / np.linalg.norm(base, axis=1, keepdims=True)
print("rows read", len(got), flush=True)
q = base[rng.integers(0, len(base), 150)] + 0.05 * rng.normal(size=(150, D)).astype(np.float32); qn = q / np.linalg.norm(q, axis=1, keepdims=True)
sim = qn @ unit.T; truth = [set(np.argsort(-s)[:K].tolist()) for s in sim]
stop, log, seen, acked = threading.Event(), [], [], []
def search():
    s, i = con(), 0
    while not stop.is_set():
        i = (i + 1) % len(q); t = time.perf_counter()
        try:
            r = s.execute(f"SELECT id FROM items ORDER BY embedding <=> {lit(q[i])} LIMIT {K}").fetchall()
            log.append((time.time(), (time.perf_counter() - t) * 1e3, {x[0] for x in r} == truth[i], None))
        except Exception as e: log.append((time.time(), 0, None, str(e)[:120]))
def write():
    s, i, g = con(), 200_000 + int(time.time()) % 1000 * 1000, np.random.default_rng(9)
    while not stop.is_set():
        i += 1; v = -base[g.integers(0, len(base))] + 0.3 * g.normal(size=D)  # (far from every query, so the true answers stay)
        t = time.perf_counter()
        try:
            s.execute(f"INSERT INTO items VALUES (%s, 1, {lit(v)})", (i,)); acked.append(i); w = (time.perf_counter() - t) * 1e3
            r = s.execute(f"SELECT id FROM items ORDER BY embedding <=> {lit(v)} LIMIT 1").fetchone()[0]; seen.append((time.time(), w, r == i, None))
        except Exception as e: seen.append((time.time(), 0, None, str(e)[:120]))
th = [threading.Thread(target=search), threading.Thread(target=search), threading.Thread(target=write)]
[t.start() for t in th]; marks = [("before", time.time())]; time.sleep(8)
places = c.execute("SELECT shardid, nodeport FROM citus_shards WHERE table_name = 'items'::regclass ORDER BY shardid").fetchall()
marks.append(("move 4 shards", time.time()))
for sid, port in places[:4]:
    to = 6001 + (port - 6000) % 4; t = time.time()
    c.execute(f"SELECT citus_move_shard_placement({sid}, '127.0.0.1', {port}, '127.0.0.1', {to}, 'force_logical')"); print(f"shard {sid}: {port} to {to} in {time.time() - t:.1f} s", flush=True)
marks.append(("drain a worker", time.time())); t = time.time()
c.execute("SELECT citus_drain_node('127.0.0.1', 6004, 'force_logical')"); print(f"drained worker 4 in {time.time() - t:.1f} s", flush=True)
marks.append(("after", time.time())); time.sleep(6); stop.set(); [t.join() for t in th]
for (name, a), b in zip(marks, [m[1] for m in marks[1:]] + [time.time()]):
    for what, l in (("search", log), ("write", seen)):
        x = [r for r in l if a <= r[0] < b]; ms = [r[1] for r in x if r[3] is None]; err = [r[3] for r in x if r[3]]
        if ms: print(f"{name:15} {what:6}: {len(ms)} done, median {np.median(ms):.1f} ms, p99 {np.percentile(ms, 99):.1f}, longest {max(ms):.0f}; wrong {sum(r[2] is False for r in x)}; errors {len(err)} {err[:1]}")
have = {r[0] for r in c.execute("SELECT id FROM items WHERE id >= 200000").fetchall()}
print("acknowledged rows", len(acked), "lost", len(set(acked) - have))
print("shards by worker", c.execute("SELECT nodeport, count(*) FROM citus_shards WHERE table_name = 'items'::regclass GROUP BY 1 ORDER BY 1").fetchall())
print("valid indexes", c.execute("SELECT result, count(*) FROM run_command_on_shards('items', $$SELECT indisvalid || ' ' || amname FROM pg_index JOIN pg_class k ON k.oid = indexrelid JOIN pg_am a ON a.oid = k.relam WHERE indrelid = '%s'::regclass AND amname = 'calipers'$$) GROUP BY 1").fetchall())
print("plan", [r[0].strip()[:70] for r in c.execute(f"EXPLAIN SELECT id FROM items ORDER BY embedding <=> {lit(q[0])} LIMIT 10").fetchall() if "Scan using" in r[0]])
bad = sum({r[0] for r in c.execute(f"SELECT id FROM items ORDER BY embedding <=> {lit(q[i])} LIMIT {K}").fetchall()} != truth[i] for i in range(150)); print("after all: wrong", bad, "of 150")
