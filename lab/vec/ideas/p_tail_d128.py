"""p_tail at delta = 2^-128 a pair (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(log2_delta=-128)
