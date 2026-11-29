"""p_tail at delta = 0.01 a query (0.001 a pair, k = 10): PQR-Search's operating point; the scorer voids it by design (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(log2_delta=-9.966)
