"""Baseline with the head taken from a PCA that weights each row by |b - mu|^-2 (rows near the centre survive most
often). Any orthonormal basis keeps the baseline's bound; only the choice of the first 128 directions changes."""
import baseline, t_lib

stages = baseline.stages


def prepare(env):
    return baseline.prepare(env, basis=t_lib.basis_wpca(env))
