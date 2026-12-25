"""Why calibrated targets 0.9 and 0.95 missed at 2M rows of Cohere 10M (JOURNAL P110).

scale10m.py (CALIBRATE=500) calibrated a partial calipers index on queries 200 to 699 of Cohere 10M's query set
and timed queries 0 to 199. At 256 and 512 lists the timed queries found 0.018 to 0.026 less than the lower
bound that calipers_calibrate stored from the other 500, at 2M and at 4M rows; from 1,024 lists the two agreed.
Either the samples differ (the timed queries are harder at few lists), or calipers_calibrate measures something
other than what the timed searches find.

This script builds the same index (the build is deterministic: P104's and P110's builds gave the same recall at
each list count) and, on that one build:

  1. searches the timed queries at 64 to 8,192 lists (calipers.probes) and counts the true 10 found (gt-<N>.i32,
     the exact search checked against a sequential scan by scale10m.py);
  2. runs calipers_calibrate on three disjoint samples, queries 0-199 (the timed ones), 200-699 (scale10m's
     sample) and 700-999, and logs each list count's mean share and stored lower bound.

If calipers_calibrate's mean on queries 0-199 equals step 1's recall at each count, the two measure the same thing
and the gap is between the samples. Nothing is timed. The other indexes on `items` are marked invalid during
step 1 and restored after.

    VECBENCH_PG=/root/vecbench/pg-sb RUN_LABEL=<build> python -I lab/vec/calgap.py 2000000
"""
import os, sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, log
import pg10m
from pg10m import connect, start, stop
from scale10m import build, drop_tablespace, text

COUNTS = (64, 128, 256, 512, 1024, 2048, 4096, 8192)
SAMPLES = (("q0-199", 0, 200), ("q200-699", 200, 700), ("q700-999", 700, 1000))


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 2_000_000
    Q, _ = pg10m.queries()
    gt = np.fromfile(ROOT / pg10m.DS / f"gt-{n}.i32", dtype=np.int32).reshape(-1, 10)
    assert len(gt) == 200, len(gt)
    texts = [text(q) for q in Q]
    start()
    try:
        with connect() as c:
            c.execute("SET max_parallel_workers_per_gather = 0")
            c.execute("SET statement_timeout = '3h'")
            have, want = c.execute("SELECT extversion, default_version FROM pg_extension JOIN pg_available_extensions ON name = extname "
                                   "WHERE extname = 'pg_calipers'").fetchone()
            if have != want:
                c.execute("ALTER EXTENSION pg_calipers UPDATE")
            name, _, _ = build(c, "calipers", n)
            try:
                allidx = [r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'items'::regclass").fetchall()]
                flip = "UPDATE pg_index SET indisvalid = %s WHERE indexrelid = ANY(%s::regclass[])"
                sql = f"SELECT id FROM items WHERE id < {n} ORDER BY embedding <=> %s::halfvec LIMIT 10"
                c.execute(flip, (False, [x for x in allidx if x != name]))
                try:
                    found = {}
                    for lists in COUNTS:
                        c.execute(f"SET calipers.probes = {lists}")
                        plan = " ".join(r[0] for r in c.execute("EXPLAIN " + sql, (texts[0],)).fetchall())
                        assert name in plan, plan
                        per = [len(set(r[0] for r in c.execute(sql, (texts[i],)).fetchall()) & set(gt[i].tolist())) / 10 for i in range(200)]
                        found[lists] = np.mean(per)
                        print(f"probes {lists}: {found[lists]:.4f} (sd {np.std(per):.3f})", flush=True)
                    c.execute("RESET calipers.probes")
                finally:
                    c.execute(flip, (True, allidx))
                log("calgap_probes", f"cohere-10m[:{n}]/halfvec", queries="q0-199", rows=n,
                    found=",".join(f"{k}:{v:.4f}" for k, v in found.items()))
                for label, a, b in SAMPLES:
                    arr = "{" + ",".join(f'"{t}"' for t in texts[a:b]) + "}"
                    rows = {l: (float(m), float(r)) for l, r, m in
                            c.execute("SELECT lists, recall, mean FROM calipers_calibrate(%s::regclass, %s::halfvec[], 10)", (name, arr)).fetchall()}
                    print(label, " ".join(f"{l}:{m:.4f}/{r:.4f}" for l, (m, r) in rows.items() if l in COUNTS), flush=True)
                    log("calgap", f"cohere-10m[:{n}]/halfvec", queries=label, rows=n,
                        mean=",".join(f"{l}:{rows[l][0]:.4f}" for l in COUNTS if l in rows),
                        stored=",".join(f"{l}:{rows[l][1]:.4f}" for l in COUNTS if l in rows))
            finally:
                if not os.environ.get("KEEP"):
                    c.execute(f"DROP INDEX IF EXISTS {name}")
            drop_tablespace(c)
    finally:
        stop()


if __name__ == "__main__":
    main()
