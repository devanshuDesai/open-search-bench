"""Approximate mode (--probes): seed 1 alone: 128 int8 coordinates + 4 bytes, raw form (no list centre), no remainder prediction, calibrated tail per level. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=128, m=0, centre=False, beta=0.0)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
