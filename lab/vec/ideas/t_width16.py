"""t_width with eight cuts, every 16 coordinates from 96 to 208, instead of four. See t_width for the bound and the inner loop."""
import t_width

stages = t_width.stages


def prepare(env):
    return t_width.prepare(env, cuts=(96, 112, 128, 144, 160, 176, 192, 208))
