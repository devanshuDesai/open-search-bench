"""Approximate mode (--probes): level 1 = 128 int8 residual coordinates + 4 bytes, calibrated tail (no sign block). See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=128, m=0)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
