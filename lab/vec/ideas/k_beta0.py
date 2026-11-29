"""Approximate mode (--probes): k_sketch without the remainder prediction (beta = 0). See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=16, m=128, beta=0.0)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
