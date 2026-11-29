"""Control: the baseline through c_code (int8 x 128, 128, then the remaining 512 in one level; 16 bytes of float numbers a level).
Only the last two levels are merged, to check the library against baseline.py before changing anything."""
import c_code

CFG = dict(h8=128, m1=128, m2=256, numbers="f32", scale=False, merge=False)
stages = c_code.stages


def prepare(env):
    return c_code.prepare(env, CFG)
