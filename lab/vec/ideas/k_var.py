"""Approximate mode (--probes): k_sketch with the remainder's slack as a per-query sd (BSA / MRQ / SAQ style) instead of |a_rem| * |r_rem|. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=16, m=128, shape="var")
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
