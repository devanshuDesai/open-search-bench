"""Negative. c_num4 plus the triangle form of the head bound, (|A_h - D_h| - |e_h|)^2 + (|A_t| - |B_t|)^2, taking the larger
of it and the Cauchy-Schwarz bound per row. Needs |D_head|^2 a row (2 more bytes). It is only tighter for rows
nearer to the query than to the origin, and those are not the rows the first level decides."""
import c_code

CFG = dict(h8=16, m1=176, numbers="bytes", scale=True, merge=True, m2=256, m16=256, bn_bits=12, tri=True)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
