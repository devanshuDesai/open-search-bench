"""Baseline with two centres: rows on the data mean mu, the query on the queries' own mean mq (from the train queries
the hill does not score). With B = P'(b - mu), Aq = P'(a - mq), delta = P'(mq - mu):
    <a - mu, b - mu> = <Aq, B> + <delta, B>,
and <delta, B> is one number per row, folded into the stored |B|^2 (free). The bound on <Aq, B> is the baseline's with
Aq's level norms, so the slack is |Aq_rest| * rho: it shrinks if the queries' mean has a tail component."""
import numpy as np

import baseline


def prepare(env):
    s = baseline.prepare(env)
    s["mq"] = env.train_queries(500)[100:].astype(np.float64).mean(0)
    delta = (s["mq"] - s["mu"]) @ s["P"]
    s["bnq"] = s["bn"] - 2 * (s["Y"] @ delta.astype(np.float32)).astype(np.float64)
    return s


def stages(env, s, q):
    A = (q.astype(np.float64) - s["mq"]) @ s["P"]
    an, known, out = ((q.astype(np.float64) - s["mu"]) ** 2).sum(), 0.0, []
    for i, (a, b) in enumerate(zip(s["starts"], s["ends"])):
        known = known + s["D"][:, a:b] @ A[a:b].astype(np.float32) + np.linalg.norm(A[a:b]) * s["err"][:, i]
        out.append(("i8", (b - a) + 16, an + s["bnq"] - 2 * (known + np.linalg.norm(A[b:]) * s["rho"][:, i]) - 2e-6))
    return out
