"""p_tail with a 48-wide head: the layout that leans to the in-memory price, delta = 2^-64 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(p=48, rest=(192, 528))
