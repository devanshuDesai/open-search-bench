"""Approximate mode (--probes): k_raw128 on residuals to the list centre (still no remainder prediction). See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=128, m=0, beta=0.0)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
