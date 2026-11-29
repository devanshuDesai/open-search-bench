"""Negative: 2 bits a coordinate on a 128-wide block (same bytes as 1 bit on 256), delta = 2^-64 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(m=128, bits=2)
