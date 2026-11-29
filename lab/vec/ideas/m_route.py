"""Multiple assignment on the routing scout's fine lists. The partition and the router are r_route's
(R_CFG: lists, build, fix, per, router, M, width); this adds second copies. M_CFG, comma-separated:

    rule    naive | soar | air     the loss that picks a row's second list among its m nearest
    lam     its weight on parallel residuals (SOAR 4 is the measured optimum; flat from 1 to 16)
    copies  rows stored / rows: the (copies - 1) n rows of lowest loss relative to the primary's get the copy
    select  ratio (as above) | air (as ratio, and never when the primary list minimises the loss) | random
    m       candidate lists per row

    R_CFG=lists=64000,build=hk,fix=6,router=graph,M=32,width=232 M_CFG=copies=1.5 \
        .venv/bin/python -I lab/vec/hill2.py m_route --note "..."

Every stored copy is a full row and is counted when its list is scanned (row_cost stays 1.0: a row
seen twice is recognised when it reaches the result heap, by its id; see notes/17-assignment.md).
Insert: route the new row with the graph asking for m lists, store it in the nearest, and in the
loss-minimising other one when its loss ratio is under the stored threshold (one float, the
(copies - 1) quantile at build time). Nothing is rebuilt."""
import os

import numpy as np

import m_spill as M
import r_route
from r_route import order  # noqa: F401

CFG = dict(rule="soar", lam=4.0, copies=1.25, select="ratio", m=16)
for kv in filter(None, os.environ.get("M_CFG", "").split(",")):
    k, v = kv.split("=")
    CFG[k] = type(CFG[k])(v)


def prepare(env):
    c, r = CFG, r_route.CFG
    state = r_route.prepare(env)
    ids, d2, dot = M.cached_geometry(env.Y, state["cent"], env.ds.name, f"{r['build']}_{r['lists']}_fix{r['fix']}", c["m"])
    j, rel = M.second(d2, dot, c["rule"], c["lam"])
    gain = {"ratio": -rel, "air": np.where(rel < 1, -rel, -np.inf), "random": np.random.default_rng(0).random(len(rel))}[c["select"]]
    state["off"], state["rows"] = M.spill(ids, np.take_along_axis(ids, j[:, None], 1)[:, 0], gain, c["copies"], len(state["cent"]))
    return state
