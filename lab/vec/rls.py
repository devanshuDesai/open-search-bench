"""Row-level security: each engine under a tenant policy, in three forms, on Cohere 1M.

The objection: a SaaS isolates its tenants with row-level security, not with a WHERE clause in
each query. Postgres adds the policy's condition to every query of a role that does not own the
table. Does the vector index still find the tenant's nearest rows, as fast, and never another
tenant's?

Table `cohere_1m_s` of skewfilters.py (Cohere 1M as halfvec(768), a skewed `tenant` column) and its
indexes. The policy, for a role that does not own the table, in three forms:
  setting  tenant = NULLIF(current_setting('app.tenant', true), '')::int
  in       tenant IN (SELECT tenant FROM rls_member WHERE member = current_user)
  any      tenant = ANY (ARRAY(SELECT tenant FROM rls_member WHERE member = current_user))
  exists   EXISTS (SELECT 1 FROM rls_member m WHERE m.tenant = cohere_1m_s.tenant AND m.member = current_user)
`setting` and `any` give the planner a value it can hand to an index as a condition; `in` and
`exists` are subqueries, which the planner keeps as filters above the scan (a policy runs before
the query's own quals, so it cannot become a join) and estimates to keep half the rows. pg_calipers
(calipers.rewrite_policies, on by default) rewrites both as the `any` form when a calipers index holds
the column; HNSW and VectorChord get them as written. The membership table is analyzed, as
autovacuum would.
Tenants 10 (1.3% of the rows), 100 (0.1%) and 1000 (86 rows). Each query: the 10 nearest rows of
the table as the role sees it, scored against the exact 10 nearest of the tenant (skewfilters.py's
truth); a row of another tenant would count as a miss, and is counted apart (`foreign`).

The roles, policies and membership rows are made in a transaction that is rolled back, with the
other engines' indexes hidden as skewfilters.py hides them. One untimed pass, then the median of
three timed passes.

    python -I lab/vec/rls.py [engine ...]   (default: calipers hnsw vchordrq; the scorecard cluster)
"""
import sys, time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skewfilters as S
from common import Dataset, log, recall

T = S.T
POLICIES = {
    "setting": "tenant = NULLIF(current_setting('app.tenant', true), '')::int",
    "in": "tenant IN (SELECT m.tenant FROM rls_member m WHERE m.member = current_user)",
    "any": "tenant = ANY (ARRAY(SELECT m.tenant FROM rls_member m WHERE m.member = current_user))",
    "exists": f"EXISTS (SELECT 1 FROM rls_member m WHERE m.tenant = {T}.tenant AND m.member = current_user)",
}
TENANTS = [(10, "tenant 10 (1.3%)"), (100, "tenant 100 (0.1%)"), (1000, "tenant 1000 (86 rows)")]
SETTINGS = {
    "calipers": [("exact", [])] + [(f"recall={r}", [f"SET calipers.recall = {r}"]) for r in (0.9, 0.99)],
    "hnsw": [(f"ef_search={e},max_scan={m}", [f"SET hnsw.ef_search = {e}", "SET hnsw.iterative_scan = relaxed_order", f"SET hnsw.max_scan_tuples = {m}"])
             for e, m in ((40, 20000), (200, 20000))],
    "vchordrq": [(f"probes={p},prefilter", [f"SET vchordrq.probes = '{p}'", "SET vchordrq.epsilon = 1.9", "SET vchordrq.prefilter = on"]) for p in (20, 80)],
}


def run(ds, engines, nq=100):
    Q = ds.queries[:nq]
    gt = S.truth(ds, ds.queries[:100])
    tenant_of, _ = S.columns(ds.n)
    with psycopg.connect(S.DSN, autocommit=True) as c:
        register_vector(c)
        names = [bytes(r[0]).decode() for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (T,)).fetchall()]
        for e in engines:
            with c.transaction(force_rollback=True):
                for other in names:
                    if other not in S.READS[e]:
                        c.execute(f"DROP INDEX {other}")
                c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
                for name in S.READS[e]:
                    c.execute(f"SELECT {'calipers_prewarm' if e == 'calipers' else 'pg_prewarm'}('{name}'::regclass)")
                c.execute(f"SELECT pg_prewarm('{T}'::regclass)")
                c.execute("CREATE TABLE rls_member (member name, tenant int)")
                c.execute(f"ALTER TABLE {T} ENABLE ROW LEVEL SECURITY")
                for form, cond in POLICIES.items():
                    c.execute(f"CREATE ROLE rls_{form}")
                    c.execute(f"GRANT SELECT ON {T}, rls_member TO rls_{form}")
                    c.execute(f"CREATE POLICY by_{form} ON {T} TO rls_{form} USING ({cond})")
                    c.execute("INSERT INTO rls_member VALUES (%s, 0)", (f"rls_{form}",))
                c.execute("ANALYZE rls_member")
                c.execute("SET LOCAL enable_seqscan = off")
                c.execute("SET LOCAL statement_timeout = '20s'")
                sql = f"SELECT id FROM {T} ORDER BY embedding <=> %s::halfvec LIMIT 10"
                for tenant, label in TENANTS:
                    truth = gt[f"tenant = {tenant}"][:nq]
                    c.execute("UPDATE rls_member SET tenant = %s", (tenant,))
                    c.execute("SELECT set_config('app.tenant', %s, true)", (str(tenant),))
                    for form in POLICIES:
                        for setting, sets in SETTINGS[e]:
                            with c.transaction(force_rollback=True):  # (a savepoint: the SET LOCALs end with it)
                                for s in sets:
                                    c.execute(s.replace("SET ", "SET LOCAL ", 1))
                                c.execute(f"SET LOCAL ROLE rls_{form}")
                                plan = S.plan_of(c, sql, Q[0])
                                if not any(n in plan for n in S.READS[e]):
                                    raise SystemExit(f"{e} under the {form} policy: the plan reads none of {S.READS[e]}:\n{plan}")
                                in_index = "Index Cond" in plan
                                cur = c.cursor(binary=True)
                                passes, timeouts = [], 0
                                for timed in (False, True, True, True):
                                    ids, ms = [], np.empty(nq)
                                    for i in range(nq):
                                        try:
                                            with c.transaction():
                                                t = time.perf_counter()
                                                rows = cur.execute(sql, (Q[i],), prepare=True).fetchall()
                                                ms[i] = (time.perf_counter() - t) * 1e3
                                        except psycopg.errors.QueryCanceled:
                                            rows, timeouts = [], timeouts + 1
                                            ms[i] = (time.perf_counter() - t) * 1e3
                                        ids.append([r[0] for r in rows])
                                    if timed:
                                        passes.append(ms)
                                    if timeouts or ms.sum() > 30e3:  # a slow setting: one pass is enough
                                        if not timed:
                                            passes.append(ms)
                                        break
                                passes.sort(key=np.median)
                                ms = passes[len(passes) // 2]
                                foreign = sum(int(tenant_of[x] != tenant) for row in ids for x in row)
                                log("rls_run", ds.name + "/halfvec", engine=e, policy=form, setting=setting, tenant=label,
                                    in_index=in_index, recall=f"{recall(ids, truth):.4f}", ms_median=f"{np.median(ms):.3f}",
                                    ms_p95=f"{np.quantile(ms, .95):.3f}", short=sum(len(x) < 10 for x in ids), foreign=foreign,
                                    timeouts=timeouts, nq=nq)
                                print(f"{e} {form:7} {label:22} {setting:28} recall {recall(ids, truth):.4f} "
                                      f"{np.median(ms):8.3f} ms short {sum(len(x) < 10 for x in ids)} foreign {foreign}", flush=True)


if __name__ == "__main__":
    run(Dataset("cohere-1m"), sys.argv[1:] or ["calipers", "hnsw", "vchordrq"])
