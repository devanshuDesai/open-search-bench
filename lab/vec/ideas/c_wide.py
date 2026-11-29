"""c_best with a wider first level, the cache score's optimum: int8 x 32 + 160 nibble coordinates (112 code bytes)."""
import c_code

CFG = dict(h8=32, m1=192, numbers="bytes", scale=True, merge=True, m2=256, m16=256, bn_bits=12, split=32)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
