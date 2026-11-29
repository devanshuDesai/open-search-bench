"""Sanity: one class, no local head: must reproduce the baseline (506.24 / 255.64) up to the 8 extra bytes level 2 declares. See t_lib for the bound and the inner loop."""
import t_lib

stages = t_lib.stages_cls


def prepare(env):
    return t_lib.prepare_cls(env, K=1, m0=128, m1=0, K0=128)
