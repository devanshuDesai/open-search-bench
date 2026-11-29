"""Negative: 128 random projections of the tail kept as numbers (Johnson-Lindenstrauss) instead of 704 signs, delta = 2^-64; idealised (projections exact, priced as int8) (see p_tail.py for the theorem and the layout)."""
from p_tail import make

prepare, stages = make(m=704, bits="jl128")
