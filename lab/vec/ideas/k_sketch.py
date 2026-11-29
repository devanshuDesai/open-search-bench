"""Approximate mode (--probes): 16 int8 residual coordinates + 128 sign bits + 4 bytes a row, then the
exact index's codes for the survivors ([0, 256), then the rest). See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=16, m=128)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
