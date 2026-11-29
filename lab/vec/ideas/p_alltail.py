"""Negative: seed 1 as written, the sign code over the whole tail (704 coordinates behind a 64-wide head), delta = 2^-64 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(p=64, m=704)
