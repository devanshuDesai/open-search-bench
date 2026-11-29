"""Lists built for the query, not for the row: 16,129 lists (62 rows each) by weighted k-means on each row averaged
with the rows that hold it among their 10 nearest (q_common.q2l, three Lloyd rounds from note 16's
k-means), every row in the list nearest to that average, one copy. The router is note 16's, unchanged:
an HNSW over the int8 centroids, raw queries, ef = width lists returned.

    Q_PART  the cached partition in data/vec/cohere-1m/q_cache (default the 768-d-graph one);
            lab/vec/scratch/q/m1_graph.py then m2_q2l.py build it (two jobs, about 6 minutes)
    R_CFG   r_route's, for the router. M=64 is the setting to use on these centroids (an M=32 graph
            strands a few raw queries among them); width (ef) 152 / 280 / 704 for 0.95 / 0.98 / 0.99

Build: the row graph (40 candidates from an IVF over the k-means lists, re-ranked on 384 coordinates),
one scatter-add, three Lloyd rounds: about 3.5 minutes at 1M on top of k-means. Insert: a new row goes
to the centroid nearest to itself (on the 100k set three quarters of the gain survives 20% of the rows
placed that way; notes/18-partition-objective.md, 2.5)."""
import os

import numpy as np

os.environ.setdefault("R_CFG", "lists=16000,per=64,router=graph,M=64,width=280")
import r_route  # noqa: E402
from q_common import CACHE  # noqa: E402
from r_route import order  # noqa: E402,F401

PART = os.environ.get("Q_PART", "cohere-1m_q2l_16129_full_s1_r3")


def prepare(env):
    z = np.load(CACHE / f"{PART}.npz")
    r_route.partition = lambda *a, **k: (z["cent"], z["assign"])  # r_route.prepare builds the router on whatever partition it is given
    return r_route.prepare(env)
