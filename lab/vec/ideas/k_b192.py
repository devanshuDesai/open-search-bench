"""Approximate mode (--probes): level 1 = 192 sign bits of the first 192 residual coordinates (rotated) + 4 bytes; no int8 head. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=0, m=192)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
