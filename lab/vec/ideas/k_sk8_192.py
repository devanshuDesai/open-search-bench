"""Approximate mode (--probes): level 1 = 8 int8 residual coordinates + 192 sign bits + 4 bytes. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=8, m=192)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
