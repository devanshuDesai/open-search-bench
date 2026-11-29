"""Best layout found for delta = 2^-128: head 80, block 256 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(p=80, rest=(192, 496), log2_delta=-128)
