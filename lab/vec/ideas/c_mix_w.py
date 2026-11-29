"""c_mix_scale with ONE error number for the first level instead of one per width: the weighted norm
sqrt(|e_8|^2 / w2 + |e_4|^2) against sqrt(w2 |A_8|^2 + |A_4|^2), w2 = 0.1 (5 bytes of numbers)."""
import c_code

CFG = dict(h8=16, m1=176, m2=384, numbers="bytes", scale=True, merge=True)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
