"""32 transform classes (k-subspaces, no centres); head = 112 global PCA coordinates + 16 local ones from the slab [112, 176): the cheapest class work that still pays. See t_lib for the bound and the inner loop."""
import t_lib

stages = t_lib.stages_cls


def prepare(env):
    return t_lib.prepare_cls(env, K=32, m0=112, m1=16, K0=176)
