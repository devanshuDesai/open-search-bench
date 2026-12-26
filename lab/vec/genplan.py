"""What a prepared statement's plan costs and finds under a filter the index does not hold, once Postgres may keep a generic plan.

After five runs with plans made for the values, Postgres compares their mean cost with that of a generic plan, and keeps the generic
one if it is not dearer. Each cell is a table size, a LIMIT and the share of rows that `price < $2` keeps. It runs NQ queries under
plan_cache_mode force_custom_plan (a plan for the values each time) and NQ under auto, after 8 runs, in turn by blocks of 10, and gives:
both plans' costs, the plan that auto kept, the median times, and the share of the true rows found.
With BOUND=1 the LIMIT is a parameter too ($3), as many drivers send it: the planner then does not know it in the generic plan.
usage: [BOUND=1] genplan.py DSN AM TABLE LABEL [RECALL]     TABLE has (id int, embedding halfvec(768), price float8) and one index, of AM"""
import os, statistics, sys, time
sys.path.insert(0, '/home/user/open-search-bench/lab/vec')
import psycopg
from pgvector import HalfVector
from pgvector.psycopg import register_vector
from common import Dataset
DSN, AM, T, LABEL, RECALL = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], float(sys.argv[5]) if len(sys.argv) > 5 else 0.95
NQ, BOUND = 40, os.environ.get("BOUND") == "1"
Q = [HalfVector(q) for q in Dataset('cohere-1m').queries[:NQ]]
c = psycopg.connect(DSN, autocommit=True, prepare_threshold=None, client_encoding="utf8"); register_vector(c)
n = c.execute(f"SELECT count(*) FROM {T}").fetchone()[0]
hv = lambda q: "'" + q.to_text() + "'::halfvec"
def cost(sql):
    top = c.execute("EXPLAIN (FORMAT JSON) " + sql).fetchone()[0][0]["Plan"]
    p = top
    while "Plans" in p: p = p["Plans"][0]
    return top["Total Cost"], p["Node Type"]
def run(name, q, lim, k):
    t0 = time.perf_counter(); r = c.execute(f"EXECUTE {name}({hv(q)}, {lim}{f', {k}' if BOUND else ''})").fetchall(); return (time.perf_counter() - t0) * 1e3, [x[0] for x in r]
for k in (10, 100):
    for share in (0.001, 0.01, 0.1, 0.33, 1.0):
        lim = share * 100
        body = f"SELECT id FROM {T} WHERE price < $2 ORDER BY embedding <=> $1 LIMIT {'$3' if BOUND else k}"
        lit = lambda q: body.replace("$1", hv(q)).replace("$2", f"{lim}::float8").replace("$3", str(k))
        c.execute(f"SET {AM}.recall = 1; SET enable_indexscan = off; SET enable_bitmapscan = off")
        true = [{x[0] for x in c.execute(lit(q)).fetchall()} for q in Q]
        c.execute(f"RESET enable_indexscan; RESET enable_bitmapscan; SET {AM}.recall = {RECALL}; RESET plan_cache_mode")
        c.execute(f"PREPARE cu(halfvec, float8{', bigint' if BOUND else ''}) AS {body}"); c.execute(f"PREPARE au(halfvec, float8{', bigint' if BOUND else ''}) AS {body}")
        custom, how = cost(lit(Q[0]))
        c.execute("SET plan_cache_mode = auto")
        for q in Q[:8]: run("au", q, lim, k)
        kept = c.execute("SELECT generic_plans, custom_plans FROM pg_prepared_statements WHERE name = 'au'").fetchone()
        gcost, ghow = cost(f"EXECUTE au({hv(Q[0])}, {lim}{f', {k}' if BOUND else ''})")
        ms, found = {"cu": [], "au": []}, {"cu": 0, "au": 0}
        for b in range(0, NQ, 10):
            for name, mode in (("cu", "force_custom_plan"), ("au", "auto")) if b // 10 % 2 == 0 else (("au", "auto"), ("cu", "force_custom_plan")):
                c.execute(f"SET plan_cache_mode = {mode}")
                for i in range(b, b + 10):
                    t, r = run(name, Q[i], lim, k); ms[name].append(t); found[name] += len(true[i] & set(r)) / max(1, len(true[i]))
        a, g = statistics.median(ms["cu"]), statistics.median(ms["au"])
        print(f"{LABEL}\trows={n}\tlimit={k}{' (bound)' if BOUND else ''}\tkeeps={share:.1%}\tcustom={how} cost {custom:.0f}, {a:.2f} ms, recall {found['cu'] / NQ:.3f}\t"
              f"auto={'generic' if kept[0] else 'custom'} {ghow} cost {gcost:.0f}, {g:.2f} ms, recall {found['au'] / NQ:.3f}\ttime {g / a:.2f}x", flush=True)
        c.execute("DEALLOCATE ALL")
