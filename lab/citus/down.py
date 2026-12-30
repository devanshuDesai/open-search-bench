import sys, time, numpy as np, psycopg
c = psycopg.connect(host="127.0.0.1", port=6000, user="postgres", autocommit=True, prepare_threshold=None)
v = "'[" + ",".join(["0.1"] * 768) + "]'"
def go(name, s):
    t = time.perf_counter()
    try: r = c.execute(s).fetchall(); print(f"{name}: {len(r)} rows in {(time.perf_counter() - t) * 1e3:.1f} ms")
    except Exception as e: print(f"{name}: ERROR after {(time.perf_counter() - t) * 1e3:.0f} ms: {str(e)[:110]!r}")
go(sys.argv[1] + ", all shards", f"SELECT id FROM items ORDER BY embedding <=> {v} LIMIT 10")
where = dict(c.execute("SELECT t, (SELECT nodeport FROM citus_shards s WHERE s.shardid = get_shard_id_for_distribution_column('tenants_items', t)) FROM generate_series(0, 49) t").fetchall())
for port in (6001, 6002): 
    t = next(k for k, p in where.items() if p == port); go(f"{sys.argv[1]}, tenant {t} on {port}", f"SELECT id FROM tenants_items WHERE tenant = {t} ORDER BY embedding <=> {v} LIMIT 10")
