"""Approximate mode (--probes): k_sketch with the sketch in the residuals' own principal basis (within-list covariance). See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=16, m=128, basis="respca")
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
