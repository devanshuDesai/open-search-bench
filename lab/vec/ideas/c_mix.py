"""Seed 1, by the certifying allocation: int8 for the 16 leading coordinates, 4 bits for the next 160
(16 + 80 code bytes, where the baseline reads 128), fixed step, one error norm per width (5 bytes of
numbers). Bits go where `delta(bits) * variance` falls fastest, not where the squared error does:
see research/vec/notes/13-codes.md section 2."""
import c_code

CFG = dict(h8=16, m1=176, m2=384, numbers="bytes", scale=False, merge=False)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
