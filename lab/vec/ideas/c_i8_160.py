"""Hedge against the nibble price: int8 only. c_meta4_final with a 160-wide first level (4 bytes of numbers; level 2 = int8 of
[160, 256); level 3 = residual bytes of [0, 256) + int8 of the rest). What my other changes are worth if 4-bit codes are not cheap to scan."""
import c_code

CFG = dict(h8=160, m1=160, m2=256, numbers="bytes", scale=False, merge=False, m16=256)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
