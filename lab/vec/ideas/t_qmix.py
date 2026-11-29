"""Baseline with a query-aware head: top eigenvectors of Kq / tail_q + Kx / tail_x (LeanVec-OOD's eigen-search form,
here the stationary point of query tail energy x row tail energy), Kq from the 400 train queries the hill does not
score. Orthonormal basis, so the baseline's bound holds unchanged."""
import baseline, t_lib

stages = baseline.stages


def prepare(env):
    return baseline.prepare(env, basis=t_lib.basis_qmix(env))
