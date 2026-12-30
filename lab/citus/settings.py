import time, numpy as np, psycopg
con = lambda: psycopg.connect(host="127.0.0.1", port=6000, user="postgres", autocommit=True, prepare_threshold=None)
c = con(); lit = lambda v: "'[" + ",".join(f"{x:.5g}" for x in v) + "]'"
def show(s, *a):
    try: print(s[:95], "->", c.execute(s, *a).fetchall() if c.execute("SELECT 1") else "")
    except Exception as e: print(s[:95], "-> ERROR", str(e)[:200])
# 1. the recall for every worker, by the role
c.execute("ALTER ROLE postgres SET calipers.recall = 0.9"); c.close(); c = con()
print("role setting: coordinator", c.execute("SHOW calipers.recall").fetchone()[0], "workers", [r[3] for r in c.execute("SELECT * FROM run_command_on_workers('SHOW calipers.recall')").fetchall()],
      "shard sessions", c.execute("SELECT DISTINCT result FROM run_command_on_shards('items', $$SELECT current_setting('calipers.recall', true) FROM (SELECT 1 FROM %s LIMIT 1) s$$)").fetchall())
v = c.execute("SELECT embedding::text FROM items WHERE id = 5").fetchone()[0]
print("what a search used:", [r[0].strip()[:110] for r in c.execute(f"EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) SELECT id FROM items ORDER BY embedding <=> '{v}' LIMIT 10").fetchall() if "ist" in r[0] and "embedding" not in r[0]][:4])
c.execute("ALTER ROLE postgres RESET calipers.recall"); c.close(); c = con()
# 2. insert by topic: centers on every node, a function that names the topic
c.execute("SELECT create_reference_table('centers')")
c.execute("CREATE OR REPLACE FUNCTION topic_of(v halfvec) RETURNS int LANGUAGE sql STABLE AS $$ SELECT topic FROM centers ORDER BY center <=> v LIMIT 1 $$")
c.execute("CREATE OR REPLACE FUNCTION near_topics(v halfvec, m int) RETURNS int[] LANGUAGE sql STABLE AS $$ SELECT array_agg(DISTINCT topic) FROM (SELECT topic FROM centers ORDER BY center <=> v LIMIT m) s $$")
t = c.execute(f"SELECT topic_of('{v}'::halfvec)").fetchone()[0]
c.execute(f"INSERT INTO docs VALUES (topic_of('{v}'::halfvec), 900001, '{v}')")
print("inserted by topic", t, c.execute("SELECT topic FROM docs WHERE id = 900001").fetchall())
near = c.execute(f"SELECT near_topics('{v}'::halfvec, 16)").fetchone()[0]
s = f"SELECT id FROM docs WHERE topic = ANY ('{{{','.join(map(str, near))}}}') ORDER BY embedding <=> '{v}' LIMIT 3"
print("array form:", [r[0].strip() for r in c.execute("EXPLAIN (COSTS OFF) " + s).fetchall() if "Task Count" in r[0]], "topics", len(near), c.execute(s).fetchall())
s1 = f"SELECT id FROM docs WHERE topic = ANY (near_topics('{v}'::halfvec, 16)) ORDER BY embedding <=> '{v}' LIMIT 3"
try: print("in one statement:", [r[0].strip() for r in c.execute("EXPLAIN (COSTS OFF) " + s1).fetchall() if "Task Count" in r[0]], c.execute(s1).fetchall())
except Exception as e: print("in one statement: ERROR", str(e)[:200])
try: c.execute("UPDATE docs SET topic = topic + 1 WHERE id = 900001"); print("topic updated")
except Exception as e: print("a topic cannot change in place:", str(e)[:120])
c.execute("DELETE FROM docs WHERE id = 900001")
# 3. worker 4 was drained: fill it again
print("before", c.execute("SELECT nodeport, count(*) FROM citus_shards WHERE table_name = 'items'::regclass GROUP BY 1 ORDER BY 1").fetchall())
c.execute("SELECT citus_set_node_property('127.0.0.1', 6004, 'shouldhaveshards', true)")
t = time.time(); c.execute("SELECT rebalance_table_shards('items', shard_transfer_mode => 'force_logical')"); print(f"balanced again in {time.time() - t:.0f} s", c.execute("SELECT nodeport, count(*) FROM citus_shards WHERE table_name = 'items'::regclass GROUP BY 1 ORDER BY 1").fetchall())
