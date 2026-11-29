"""Approximate mode (--probes): k_b160 calibrated at alpha = 0.0005, for when kept >= 0.998 has to hold on every 100-query sample and not only on average. See k_lib for the rule and its calibration."""
import k_lib

CFG = dict(h8=0, m=160, beta=0.0, alpha=0.0005)
stages = k_lib.stages


def prepare(env):
    return k_lib.prepare(env, CFG)
