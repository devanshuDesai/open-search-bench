"""64 transform classes (k-subspaces, no centres); head = 96 global PCA coordinates + 32 local ones from the slab [96, 224). The 1M-row configuration: at 100k its class work is charged ten times what a 1M table would pay per row. See t_lib for the bound and the inner loop."""
import t_lib

stages = t_lib.stages_cls


def prepare(env):
    return t_lib.prepare_cls(env, K=64, m0=96, m1=32, K0=224)
