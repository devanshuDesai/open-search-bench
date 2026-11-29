"""16 k-means classes with centres; head = 96 global PCA coordinates + 32 local ones from the slab [96, 352). See t_lib for the bound and the inner loop."""
import t_lib

stages = t_lib.stages_cls


def prepare(env):
    return t_lib.prepare_cls(env, K=16, m0=96, m1=32, K0=352, rounds=0, centre=True)
