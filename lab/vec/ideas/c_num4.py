"""c_final with 4 bytes of numbers in level 1 instead of 5: |B|^2 in 12 bits (rounded down) shares two bytes
with the 4-bit index of the row's scale; then the tail norm and the merged error norm, a byte each."""
import c_code

CFG = dict(h8=16, m1=176, numbers="bytes", scale=True, merge=True, m2=256, m16=256, bn_bits=12)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
