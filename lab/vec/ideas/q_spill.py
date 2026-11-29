"""q_q2l's lists with a second copy for a quarter of the rows, chosen by the assignment scout's rule
(notes/17-assignment.md: second list by SOAR's loss against the residual to the row's *first* list,
which here is the query-to-list one, not the nearest; the rows whose loss is lowest relative to the
first list's own get the copy). Router as q_q2l; with these centroids it wants R_CFG M=64.

    Q_SPILL  the cached layout in data/vec/cohere-1m/q_cache, an (n, 2) array of lists, -1 = no copy
             (lab/vec/scratch/q/m4_spill.py builds them; default SOAR, 1.25 copies)

Insert: route the row asking for 16 lists, store it in the nearest and, when its SOAR loss ratio is
under the stored threshold, in the loss-minimising other one (note 17's insert rule, unchanged)."""
import os

import numpy as np

import q_q2l
from a_baseline import pack
from q_common import CACHE
from q_q2l import order  # noqa: F401

SPILL = os.environ.get("Q_SPILL", "cohere-1m_q2l_soar_1.25")


def prepare(env):
    state = q_q2l.prepare(env)
    w = np.load(CACHE / f"{SPILL}.npy")
    extra = np.flatnonzero(w[:, 1] >= 0)
    state["off"], by_list = pack(np.concatenate([w[:, 0], w[extra, 1]]), len(state["cent"]))
    state["rows"] = np.concatenate([np.arange(env.n), extra])[by_list]
    return state
