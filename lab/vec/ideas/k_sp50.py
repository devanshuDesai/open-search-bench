"""Approximate mode (--probes): k_sketch with the last level spending 50% of the miss budget instead of 25%. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=16, m=128, spend=(0.05, 0.5))
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
