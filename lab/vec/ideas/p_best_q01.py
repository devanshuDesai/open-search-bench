"""Best layout found for delta = 0.01 a query (0.001 a pair): head 16, block 256; voided by the scorer by design (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(p=16, rest=(192, 560), log2_delta=-9.966)
