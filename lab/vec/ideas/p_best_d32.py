"""Best layout found for delta = 2^-32: head 32, block 256 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(p=32, rest=(192, 544), log2_delta=-32)
