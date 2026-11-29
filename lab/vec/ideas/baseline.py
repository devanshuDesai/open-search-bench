"""The index as built: PCA basis, int8 codes in levels of 128, 128, 256, 256 coordinates, and per
row and level the code's error norm and the norm of the coordinates not yet covered.

    <a, b> <= <A_read, decoded> + sum over read levels |A_level| * err_level + |A_rest| * rho

(The weight-rounding allowance of the real scan is left out: it is recomputed away for survivors.)
Each level reads its codes (int8) and 16 bytes of per-row numbers.
"""
import numpy as np

LEVELS = (128, 128, 256, 256)
CLIP = 4.0


def pca(X, sample=100_000, chunk=20_000):
    """Mean, principal directions (columns, largest variance first) and variances of the first `sample` rows."""
    n = min(sample, len(X))
    mu = sum(np.asarray(X[i : i + chunk], dtype=np.float64).sum(0) for i in range(0, n, chunk)) / n
    cov = np.zeros((X.shape[1], X.shape[1]))
    for i in range(0, n, chunk):
        c = np.asarray(X[i : min(i + chunk, n)], dtype=np.float64) - mu
        cov += c.T @ c
    w, v = np.linalg.eigh(cov / (n - 1))
    o = np.argsort(w)[::-1]
    return mu, v[:, o], np.maximum(w[o], 0)


def rotate(env, mu, P, chunk=20_000):
    """The base rows in the basis P, centred on mu, as float32 (built in chunks to stay small in memory)."""
    Y = np.empty((env.n, P.shape[1]), dtype=np.float32)
    for i in range(0, env.n, chunk):
        Y[i : i + chunk] = (np.asarray(env.X[i : i + chunk], dtype=np.float64) - mu) @ P
    return Y


def prepare(env, levels=LEVELS, basis=None):
    mu, P, lam = basis or pca(env.X)
    Y = rotate(env, mu, P)
    step = (np.sqrt(lam) * CLIP / 127 + 1e-30).astype(np.float32)
    ends = np.cumsum(levels)
    starts = ends - np.array(levels)
    D = np.empty_like(Y)  # what the int8 codes decode to
    err, rho, bn = np.empty((env.n, len(levels))), np.empty((env.n, len(levels))), np.empty(env.n)
    for i in range(0, env.n, 20_000):
        y = Y[i : i + 20_000].astype(np.float64)
        d = np.clip(np.round(y / step), -127, 127) * step
        D[i : i + 20_000] = d
        e2, y2 = (y - d) ** 2, y**2
        tail2 = np.concatenate([np.cumsum(y2[:, ::-1], 1)[:, ::-1], np.zeros((len(y), 1))], 1)
        err[i : i + 20_000] = np.stack([np.sqrt(e2[:, a:b].sum(1)) for a, b in zip(starts, ends)], 1)
        rho[i : i + 20_000], bn[i : i + 20_000] = np.sqrt(tail2[:, ends]), y2.sum(1)
    return dict(mu=mu, P=P, Y=Y, D=D, err=err, rho=rho, bn=bn, starts=starts, ends=ends, lam=lam)


def stages(env, s, q):
    A = (q.astype(np.float64) - s["mu"]) @ s["P"]
    an, known, out = (A**2).sum(), 0.0, []
    for i, (a, b) in enumerate(zip(s["starts"], s["ends"])):
        known = known + s["D"][:, a:b] @ A[a:b].astype(np.float32) + np.linalg.norm(A[a:b]) * s["err"][:, i]
        upper_ip = known + np.linalg.norm(A[b:]) * s["rho"][:, i]
        out.append(("i8", (b - a) + 16, an + s["bn"] - 2 * upper_ip - 1e-6))
    return out
