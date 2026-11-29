"""The control that should lose: every row also in its second-nearest list (copies 2.0), on 16,000
lists with the graph router. Scored 27,248 at 0.98 against one copy's 28,094 and 18,004 for a quarter
of the copies placed by m_route's default rule. R_CFG and M_CFG still override (see m_route)."""
import os

os.environ.setdefault("R_CFG", "lists=16000,per=64,router=graph,M=32,width=264")
os.environ.setdefault("M_CFG", "rule=naive,copies=2.0")
from m_route import order, prepare  # noqa: E402,F401
