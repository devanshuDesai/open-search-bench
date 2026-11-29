"""Negative: the baseline's 128-wide int8 first level, then the sign-coded block as a second stage of its own on the survivors, delta = 2^-64 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(p=128, rest=(128, 256, 256), where=2)
