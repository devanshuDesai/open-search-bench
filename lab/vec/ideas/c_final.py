"""c_l2 with a better last level: one more byte for each of the first 256 coordinates (an int8 code of what
the 8-bit code left, step = the row's largest residual / 127), read only by the ~130 rows that reach level 3.
It repairs the coordinates the nibble band clipped, so fewer rows go to the heap. Index: about 1,042 bytes a row instead of 778."""
import c_code

CFG = dict(h8=16, m1=176, numbers="bytes", scale=True, merge=True, m2=256, m16=256)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
