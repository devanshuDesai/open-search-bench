"""Approximate mode (--probes): k_b160 with the remainder prediction (beta fitted; one more byte a row). See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=0, m=160)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
