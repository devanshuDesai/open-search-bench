"""Approximate mode (--probes): k_sketch calibrated at alpha = 0.005 (below the asked kept; for the kept-versus-cost curve). See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=16, m=128, alpha=0.005)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
