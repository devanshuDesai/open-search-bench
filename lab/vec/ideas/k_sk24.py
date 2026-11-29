"""Approximate mode (--probes): level 1 = 24 int8 residual coordinates + 128 sign bits + 4 bytes. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=24, m=128)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
