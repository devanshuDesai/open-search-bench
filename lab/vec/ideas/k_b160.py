"""Approximate mode (--probes): level 1 = 160 sign bits of the first 160 residual coordinates (rotated) + 4 bytes; no int8 head, no remainder prediction. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=0, m=160, beta=0.0)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
