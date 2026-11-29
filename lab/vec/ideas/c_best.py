"""Scout c's best, = c_num4 with 32 bytes of the band split 5 + 3 bits instead of 4 + 4 (the band's 32 leading
coordinates get 5 bits, its 32 last get 3; the merged error norm weights them 0.5 and 1.9). See c_code.py for
the layout, the inner loop and why the bound holds; research/vec/notes/13-codes.md for how it was reached.

Level 1 (every row): int8 x 16, nibble bytes x 80 (160 coordinates), 4 bytes of numbers = 100 bytes, priced 132.
Level 2: the 80 low-nibble bytes, int8 x 80 ([176, 256)), 4 bytes. Level 3: 256 residual bytes, int8 x 512, 3 numbers.
Whole index: 1024 code bytes + 17 bytes of numbers a row (baseline: 768 + 64)."""
import c_code

CFG = dict(h8=16, m1=176, numbers="bytes", scale=True, merge=True, m2=256, m16=256, bn_bits=12, split=32)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
