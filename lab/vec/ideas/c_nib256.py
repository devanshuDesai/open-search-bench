"""Seed 1, plain: 256 coordinates at 4 bits in the first level (128 nibble bytes + 4 bytes of numbers),
fixed step 0.335 sigma, no scale. Level 2 reads the low nibbles and 128 more int8 coordinates."""
import c_code

CFG = dict(h8=0, m1=256, m2=384, numbers="bytes", scale=False, merge=False)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
