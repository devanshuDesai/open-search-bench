"""Approximate mode (--probes): k_sketch without the sign estimate's own slack term (z1 = 0): one scale, the remainder's. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=16, m=128, z1=0.0)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
