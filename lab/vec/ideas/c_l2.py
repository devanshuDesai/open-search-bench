"""c_mix_w with a smaller second level: it stops at coordinate 256 (the spectrum's cliff) instead of 384.
Level 2 = low nibbles of the band + int8 of [176, 256) + 4 bytes of numbers; level 3 = int8 of [256, 768)."""
import c_code

CFG = dict(h8=16, m1=176, numbers="bytes", scale=True, merge=True, m2=256)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
