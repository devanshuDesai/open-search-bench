"""Negative: no deterministic head, sign code of the whole Haar-rotated vector (the RaBitQ / PQR-Search layout), delta = 2^-64 (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(p=0, m=768, rest=(128, 128, 256, 256))
