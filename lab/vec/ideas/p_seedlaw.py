"""Negative control: p_tail with the assignment's sketch of the bound (two-sided 2 exp(-eps^2/2), additive, not solved for rho), delta = 2^-64 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(law="seed")
