"""Seed 2: the baseline's codes, the row's numbers in 4 bytes instead of 16.

Level 1 reads |B|^2 in 16 bits (rounded down) and two bytes: the error norm and the tail norm, each
an index into a 256-entry table of the values' quantiles, rounded up. Later levels read two bytes.
The bound is the baseline's with numbers that are no smaller (errors, tail) or no larger (|B|^2)
than the true ones, so it still holds. Whole index: 768 code bytes + 4 + 2 + 1 = 775 bytes a row."""
import c_code

CFG = dict(h8=128, m1=128, m2=256, numbers="bytes", scale=False, merge=False)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
