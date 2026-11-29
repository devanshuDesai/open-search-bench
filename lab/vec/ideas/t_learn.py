"""Baseline with a head subspace trained by gradient descent over rotations on a smooth count of first-level
survivors, on the 400 train queries the hill does not score. Orthonormal basis: the baseline's bound holds unchanged.
Kept as a warning: it halves the survivors of its training queries and raises everyone else's."""
import baseline, t_lib

stages = baseline.stages


def prepare(env):
    return baseline.prepare(env, basis=t_lib.basis_learned(env))
