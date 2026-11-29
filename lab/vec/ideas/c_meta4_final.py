"""c_meta4 (the baseline's int8 codes, 4-byte numbers) with c_final's last level: a residual byte for each of [0, 256),
read by the ~100 rows that reach level 3. Shows what the last level is worth without any change to the first."""
import c_code

CFG = dict(h8=128, m1=128, m2=256, numbers="bytes", scale=False, merge=False, m16=256)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
