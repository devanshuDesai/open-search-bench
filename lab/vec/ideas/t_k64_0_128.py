"""64 transform classes (k-subspaces, no centres) with a fully local head: 128 mixed-covariance directions from the first 256 PCA coordinates. For scale only: its class work (a 128x256 product per class) is 126 a row at 100k rows, 12.6 at 1M, 1.3 at 10M. See t_lib for the bound and the inner loop."""
import t_lib

stages = t_lib.stages_cls


def prepare(env):
    return t_lib.prepare_cls(env, K=64, m0=0, m1=128, K0=256)
