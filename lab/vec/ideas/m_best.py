"""The assignment scout's best: r_best's 64,000 lists and graph router, plus a second copy, in the
list that minimises SOAR's loss (lam 4, 16 candidate lists), for the half of the rows where that
loss is lowest relative to the primary list's. copies = 1.5.
`width` is the graph's ef: 128 for 0.95, 440 for 0.98 and 0.99. Scored 5,287 / 11,673 / 18,848
against one copy's 7,749 / 19,410 / 36,086. With M_CFG=copies=1.25: 5,229 / 12,142 / 20,686 at
width 192 / 368 / 696. R_CFG and M_CFG still override (see m_route, r_route)."""
import os

os.environ.setdefault("R_CFG", "lists=64000,build=hk,fix=6,router=graph,M=32,width=440")
os.environ.setdefault("M_CFG", "rule=soar,lam=4,copies=1.5")
from m_route import order, prepare  # noqa: E402,F401
