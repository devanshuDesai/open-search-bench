"""The routing scout's best: 64,000 lists (two-level k-means + 6 Lloyd rounds on the 128 leading
coordinates, one copy of each row), probed in the order an HNSW (M=32) over their int8 centroids
returns. `width` is the graph's ef = lists returned: 258 for 0.95, 676 for 0.98, 1,268 for 0.99.
The partition takes about 7 minutes to build when it is not in data/vec/<dataset>/r_cache.
R_CFG still overrides (see r_route)."""
import os

os.environ.setdefault("R_CFG", "lists=64000,build=hk,fix=6,router=graph,M=32,width=1268")
from r_route import order, prepare  # noqa: E402,F401
