"""Seed 3 on top of c_mix: one scale a row for the nibble band (block floating point: the step is
scale * 0.335 sigma_j, the scale the best of 16 for that row's error norm). One more byte of numbers (6)."""
import c_code

CFG = dict(h8=16, m1=176, m2=384, numbers="bytes", scale=True, merge=False)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
