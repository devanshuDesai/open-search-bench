"""The int16 copy of an index's basis, on against off, over PAIRS fresh pairs of connections to one server: in each pair
one backend searches with calipers.int16_basis on and one with it off ("aa": off in both, the noise), in turns of TURN
queries, the order swapped each turn; which connection is made first alternates. The index must be built WITH
(int16_basis = true). CPU of each backend from /proc/PID/schedstat, summed over a pair's QUERIES (single short queries
cannot be timed by it: its counter may not move between two reads). Prints the ratio of the CPU, on / off, with a 95%
t interval over the pairs: one pair of identical connections can differ by 10% or more, so many queries on one pair
give an interval that is far too narrow (JOURNAL P147).
usage: int16pairs.py LABEL PAIRS QUERIES ab|aa TURN cells..."""
import sys
sys.path.insert(0, '/home/user/open-search-bench/lab/vec')
import numpy as np, psycopg
from pgvector.psycopg import register_vector
from common import Dataset
label, pairs, m, mode, turn, names = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], int(sys.argv[5]), sys.argv[6:]
DSN = "host=localhost port=28900 user=bench dbname=postgres"
co = Dataset('cohere-1m')
F = lambda keep: f"WHERE (id %% {keep}) = 7"
cells = {"1/10000": ("cohere_1m", "cohere_1m_calipers", "", F(10000)), "1/1000": ("cohere_1m", "cohere_1m_calipers", "", F(1000)),
         "all": ("cohere_1m", "cohere_1m_calipers", "", ""), "half-all": ("cohere_1m_s", "cohere_1m_s_calipers", "::halfvec", "")}
dec = lambda x: x.decode() if isinstance(x, (bytes, bytearray)) else x
cpu = lambda pid: int(open(f"/proc/{pid}/schedstat").read().split()[0])
rng = np.random.default_rng(1)
for name in names:
    table, index, cast, where = cells[name]
    sql = f"SELECT id FROM {table} {where} ORDER BY embedding <=> %s{cast} LIMIT 10"
    flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
    admin = psycopg.connect(DSN, autocommit=True)
    others = [dec(r[0]) for r in admin.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass AND NOT indisunique AND indisvalid", (table,)).fetchall() if dec(r[0]) != index]
    admin.execute(flip, (False, others))
    try:
        ratios, med, same = [], [], 0
        for p in range(pairs):
            conns = [None, None]
            for k in ((0, 1) if p % 2 == 0 else (1, 0)):
                c = psycopg.connect(DSN, autocommit=True); register_vector(c)
                on = mode == "ab" and k == 0
                for x in ("enable_seqscan = off", "enable_bitmapscan = off", f"calipers.int16_basis = {'on' if on else 'off'}", "calipers.probes = 0"):
                    c.execute("SET " + x)
                conns[k] = (c, c.info.backend_pid)
            tot = np.zeros(2)
            for k in (0, 1):  # (warm)
                for q in co.queries[:30]: conns[k][0].execute(sql, (q,), binary=True, prepare=True).fetchall()
            for b in range(m // turn):
                qs, ids = [co.queries[(p * m + b * turn + i) % len(co.queries)] for i in range(turn)], [None, None]
                for k in ((0, 1) if b % 2 == 0 else (1, 0)):
                    c, pid = conns[k]
                    t0 = cpu(pid)
                    ids[k] = [c.execute(sql, (q,), binary=True, prepare=True).fetchall() for q in qs]
                    tot[k] += (cpu(pid) - t0) / 1e3
                same += sum(x == y for x, y in zip(*ids))
            for c, _ in conns: c.close()
            ratios.append(np.log(tot[0] / tot[1])); med.append(tot / m)
    finally:
        admin.execute(flip, (True, others)); admin.close()
    r = np.array(ratios); half = {8: 2.365, 10: 2.262, 12: 2.201, 16: 2.131, 20: 2.093, 24: 2.069}[pairs] * r.std(ddof=1) / pairs ** .5
    med = np.median(np.array(med), axis=0)
    print(f"int16_pairs\t{label}\t{mode}\t{name}\tturn={turn}\tpairs={pairs}\tqueries={pairs * m}\tfirst_us={med[0]:.1f}\tsecond_us={med[1]:.1f}\tratio={np.exp(r.mean()):.4f}\tci_lo={np.exp(r.mean() - half):.4f}\tci_hi={np.exp(r.mean() + half):.4f}\tpairs_from={np.exp(r.min()):.3f}\tto={np.exp(r.max()):.3f}\tsame_ids={same}/{pairs * m}", flush=True)
