"""Control for t_width: the same code path with every query reading a first level of 144 coordinates. See t_width."""
import t_width

stages = t_width.stages


def prepare(env):
    return t_width.prepare(env, cuts=(128, 144), fixed=144)
