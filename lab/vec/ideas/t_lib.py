"""Scout t's shared code: bases other than the data's PCA, and heads that are local to a class of rows.

Global bases (`complete`): any orthonormal P gives <a - mu, b - mu> = <P'(a - mu), P'(b - mu)>, so the
baseline's bound holds unchanged; only which coordinates are read first differs.

Class-local heads (`prepare_cls` / `stages_cls`). Rows are split into K classes (k-means on the leading
PCA coordinates; a class is a set of the kernel's lists). In the PCA basis, with B the row, c its class's
centre (zero from coordinate K0 on) and R = B - c:

    <A, B> = <A, c> + <A, R>                                   (one inner product per class and query)
    <A, R> = <A[:m0], R[:m0]> + <U'A_S, U'R_S> + <A_perp, R_perp>

where S = [m0, K0) is a slab of coordinates and U (|S| x m1, orthonormal columns, one per class) spans the
class's local head inside the slab. The three parts are an orthogonal decomposition of R^d (the first m0
axes, span U, and everything orthogonal to both), so
    |R_perp|^2 = |R|^2 - |R[:m0]|^2 - |U'R_S|^2 = rho1^2 (stored),   |A_perp|^2 = |A|^2 - |A[:m0]|^2 - |U'A_S|^2,
and Cauchy-Schwarz gives <A_perp, R_perp> <= |A_perp| rho1. The m0 + m1 head values are int8 codes with a
stored error norm e1, charged |A_head| e1 as in the baseline. Later levels read the *global* coordinates
[m0, L2), [L2, 512), [512, 768) of R and use the baseline's bound (the local head is not needed once the
slab's own coordinates are known), so only the first level asks anything of the query per class:

    per class and query:  hq = U'A_S  (m1 x |S| multiply-adds),  <A, c>  (K0),  two square roots.
    per row, level 1:     sdot over m0 codes against A[:m0] (shared), sdot over m1 codes against hq of the
                          row's class; the same loop as the baseline with the weights swapped per class.

U is the stationary point of (query tail energy) x (row tail energy) over orthonormal heads: the top m1
eigenvectors of Sa / tail_a + Sb / tail_b, Sa the queries' covariance in the slab (the data's: queries are
distributed as rows) and Sb the class's. The class work is charged as a group stage: (m1 |S| + K0) float32
per class (m1 |S| without centres), share = 1 / class size. Classes chosen for the transform (rounds > 0) are not
compact in space: the kernel's lists would be cut inside each class.
"""
import numpy as np

from baseline import CLIP, pca, rotate


def complete(U, cov):
    """Orthonormal basis of R^d whose first m columns span U (d x m); head and complement each turned to
    their own principal axes of `cov`, largest variance first. Returns (P, variances)."""
    m = U.shape[1]
    Q = np.linalg.qr(U, mode="complete")[0]
    parts = []
    for B in (Q[:, :m], Q[:, m:]):
        w, v = np.linalg.eigh(B.T @ cov @ B)
        parts.append((B @ v[:, ::-1], np.maximum(w[::-1], 0)))
    return np.concatenate([p for p, _ in parts], 1), np.concatenate([w for _, w in parts])


def kmeans(Z, K, iters=15, seed=0):
    """Plain Lloyd on float32 rows; returns each row's class."""
    C = Z[np.random.default_rng(seed).choice(len(Z), K, replace=False)].astype(np.float32)
    for _ in range(iters):
        a = ((C**2).sum(1)[None] - 2 * Z @ C.T).argmin(1)
        for k in range(K):
            if (a == k).any():
                C[k] = Z[a == k].mean(0)
    return a


def mixed_head(Sb, sa, m1, iters=4):
    """Orthonormal |S| x m1 head minimising (sum of sa outside the head) x (trace of Sb outside it); sa is a diagonal."""
    if m1 == 0:
        return np.zeros((len(sa), 0))
    ta, tb = np.sort(sa)[::-1][m1:].sum(), np.sort(np.linalg.eigvalsh(Sb))[::-1][m1:].sum()
    for _ in range(iters):
        U = np.linalg.eigh(np.diag(sa) / ta + Sb / tb)[1][:, ::-1][:, :m1]
        ta, tb = sa.sum() - (U**2 * sa[:, None]).sum(), np.trace(Sb) - ((Sb @ U) * U).sum()
    return U


def prepare_cls(env, K=16, m0=96, m1=32, K0=224, L2=256, rounds=2, centre=False):
    """rounds > 0: classes are chosen for the transform (k-subspaces: a row goes to the class whose head leaves it
    the shortest tail, heads are refitted), starting from k-means on the leading coordinates. centre: subtract a
    class centre (costs K0 more floats per class and query)."""
    mu, P, lam = pca(env.X)
    R = rotate(env, mu, P)  # becomes the residuals, in place
    n, d = R.shape
    cls = kmeans(np.ascontiguousarray(R[:, :64]), K) if K > 1 else np.zeros(n, dtype=np.int64)
    bn = np.concatenate([(R[i : i + 20_000].astype(np.float64) ** 2).sum(1) for i in range(0, n, 20_000)])
    cent, U = np.zeros((K, d)), np.zeros((K, K0 - m0, m1))
    U[:, :m1, :] = np.eye(m1)
    S = np.ascontiguousarray(R[:, m0:K0])

    def fit():
        for k in range(K):
            Rs = S[cls == k].astype(np.float64)
            if len(Rs) > m1:
                U[k] = mixed_head(Rs.T @ Rs / len(Rs), lam[m0:K0], m1)

    fit()
    for _ in range(rounds if (K > 1 and m1 and not centre) else 0):
        cls = np.stack([((S @ U[k].astype(np.float32)) ** 2).sum(1) for k in range(K)], 1).argmax(1)
        fit()
    del S
    H, stepl, members = np.zeros((n, m1)), np.ones((K, m1)), []
    for k in range(K):
        idx = np.flatnonzero(cls == k)
        members.append(idx)
        if centre:
            cent[k, :K0] = R[idx, :K0].mean(0, dtype=np.float64)
            R[idx, :K0] -= cent[k, :K0].astype(np.float32)
            Rs = R[idx, m0:K0].astype(np.float64)
            U[k] = mixed_head(Rs.T @ Rs / len(idx), lam[m0:K0], m1)
        H[idx] = R[idx, m0:K0].astype(np.float64) @ U[k]
        if len(idx):
            stepl[k] = np.sqrt((H[idx] ** 2).mean(0)) * CLIP / 127 + 1e-30
    sd = np.sqrt(np.concatenate([(R[i : i + 20_000].astype(np.float64) ** 2).sum(0)[None] for i in range(0, n, 20_000)]).sum(0) / n)
    step = (sd * CLIP / 127 + 1e-30).astype(np.float32)
    D = np.empty_like(R)
    ends = (m0, L2, 512, d)
    num = {k: np.zeros(n) for k in ("e1g", "e2", "e3", "e4", "rho1", "rho2", "rho3", "r2")}
    nrm = lambda v: np.sqrt((v**2).sum(1))
    for i in range(0, n, 20_000):
        r = slice(i, i + 20_000)
        y = R[r].astype(np.float64)
        dd = np.clip(np.round(y / step), -127, 127) * step
        D[r] = dd
        e = y - D[r]
        num["e1g"][r], num["e2"][r], num["e3"][r], num["e4"][r] = nrm(e[:, :m0]), nrm(e[:, m0:L2]), nrm(e[:, L2:512]), nrm(e[:, 512:])
        num["rho2"][r], num["rho3"][r], num["r2"][r] = nrm(y[:, L2:]), nrm(y[:, 512:]), (y**2).sum(1) - (y[:, :m0] ** 2).sum(1)
    del R
    sl = stepl[cls]
    Dl = np.clip(np.round(H / sl), -127, 127) * sl
    e1 = np.sqrt(num["e1g"] ** 2 + ((H - Dl) ** 2).sum(1))
    num["rho1"] = np.sqrt(np.maximum(num["r2"] - (H**2).sum(1), 0))
    size = np.maximum(np.bincount(cls, minlength=K), 1).astype(np.float64)
    return dict(mu=mu, P=P, D=D, Dl=Dl.astype(np.float32), e1=e1, bn=bn, cls=cls, members=members, cent=cent, U=U, size=size,
                cfg=(K, m0, m1, K0, L2), class_bytes=4.0 * (m1 * (K0 - m0) + (K0 if centre else 0)), **num)


def stages_cls(env, s, q):
    K, m0, m1, K0, L2 = s["cfg"]
    A = (q.astype(np.float64) - s["mu"]) @ s["P"]
    A32, an, cls, nr = A.astype(np.float32), (A**2).sum(), s["cls"], lambda a, b: np.linalg.norm(A[a:b])
    ac = (s["cent"] @ A)[cls]                               # <A, c> of the row's class
    hq = np.einsum("ksm,s->km", s["U"], A[m0:K0])           # the query's local head, per class
    h2 = (hq**2).sum(1)
    ahead, arest = np.sqrt(nr(0, m0) ** 2 + h2)[cls], np.sqrt(np.maximum(an - nr(0, m0) ** 2 - h2, 0))[cls]
    out = [("f32", s["class_bytes"] / s["size"][cls], np.zeros(env.n), 1.0 / s["size"][cls])]  # the class work; no bound from it
    g = s["D"][:, :m0] @ A32[:m0] if m0 else np.zeros(env.n)
    loc = np.zeros(env.n)
    for k, idx in enumerate(s["members"]):
        loc[idx] = s["Dl"][idx] @ hq[k].astype(np.float32)
    out.append(("i8", m0 + m1 + 16, an + s["bn"] - 2 * (ac + g + loc + ahead * s["e1"] + arest * s["rho1"]) - 1e-6))
    known = ac + g + nr(0, m0) * s["e1g"]
    for (a, b), e, rho, extra in (((m0, L2), "e2", "rho2", 24), ((L2, 512), "e3", "rho3", 16), ((512, env.d), "e4", None, 16)):
        known = known + s["D"][:, a:b] @ A32[a:b] + nr(a, b) * s[e]
        out.append(("i8", (b - a) + extra, an + s["bn"] - 2 * (known + (nr(b, env.d) * s[rho] if rho else 0.0)) - 1e-6))
    return out


# ---- global bases (one rotation for the whole table; the baseline's bound and layout unchanged) ----

def cov_of(env, mu):
    c = np.zeros((env.d, env.d))
    for i in range(0, env.n, 20_000):
        x = np.asarray(env.X[i : i + 20_000], dtype=np.float64) - mu
        c += x.T @ x
    return c / (env.n - 1)


def held_queries(env):
    """Train queries the hill does not score (its 100 are the first 100 of the train split)."""
    return env.train_queries(500)[100:].astype(np.float64)


def basis_wpca(env, power=-2.0, m=128):
    """PCA with each row weighted by |b - mu|^power: rows near the centre are the ones that survive most often."""
    mu, P, lam = pca(env.X)
    c = np.zeros((env.d, env.d))
    for i in range(0, env.n, 20_000):
        x = np.asarray(env.X[i : i + 20_000], dtype=np.float64) - mu
        c += (x * ((x**2).sum(1) ** (power / 2))[:, None]).T @ x
    U = np.linalg.eigh(c)[1][:, ::-1][:, :m]
    return (mu, *complete(U, cov_of(env, mu)))


def basis_qmix(env, m=128):
    """Query-aware head (LeanVec-OOD's eigen-search form): top eigenvectors of Kq / tail_q + Kx / tail_x, the
    stationary point of (query tail energy) x (row tail energy), from the held-back train queries."""
    mu, P, lam = pca(env.X)
    Q = held_queries(env) - mu
    Kx, Kq = cov_of(env, mu), Q.T @ Q / len(Q)
    U = P[:, :m]
    for _ in range(4):
        tq, tx = np.trace(Kq) - ((Kq @ U) * U).sum(), np.trace(Kx) - ((Kx @ U) * U).sum()
        U = np.linalg.eigh(Kq / tq + Kx / tx)[1][:, ::-1][:, :m]
    return (mu, *complete(U, Kx))


def basis_learned(env, m=128, K0=256, T=0.02, lr=0.05, iters=120, rows=40_000):
    """Head subspace inside the first K0 PCA coordinates, trained by gradient descent on a smooth count of
    first-level survivors of the held-back train queries (Stiefel manifold, QR retraction)."""
    mu, P, lam = pca(env.X)
    rng = np.random.default_rng(0)
    sub = np.sort(rng.choice(env.n, rows, replace=False))
    Xs = np.asarray(env.X, dtype=np.float32)[sub].astype(np.float64) - mu
    bs, Ys = (Xs**2).sum(1).astype(np.float32), (Xs @ P[:, :K0]).astype(np.float32)
    Q = held_queries(env)
    tt = np.empty(len(Q), dtype=np.float32)
    xn = np.concatenate([(np.asarray(env.X[i : i + 20_000], dtype=np.float64) ** 2).sum(1) for i in range(0, env.n, 20_000)])
    for j, q in enumerate(Q):  # the true 10th distance of each training query (training queries only)
        tt[j] = np.partition(xn + (q**2).sum() - 2 * (np.asarray(env.X) @ q.astype(np.float32)).astype(np.float64), 9)[9]
    At, at = ((Q - mu) @ P[:, :K0]).astype(np.float32), ((Q - mu) ** 2).sum(1).astype(np.float32)
    W = np.eye(K0, m, dtype=np.float32)
    for _ in range(iters):
        hb, hq = Ys @ W, At @ W
        rho, ar = np.sqrt(np.maximum(bs - (hb**2).sum(1), 1e-12)), np.sqrt(np.maximum(at - (hq**2).sum(1), 1e-12))
        z = 2 * (hq @ hb.T + ar[:, None] * rho[None]) - (at[:, None] + bs[None] - tt[:, None])
        s = 1 / (1 + np.exp(-np.clip(z / T, -30, 30)))
        G = s * (1 - s) / T / z.size
        g = At.T @ (2 * (G @ hb) - 2 * (G @ rho)[:, None] * hq / ar[:, None]) + Ys.T @ (2 * (G.T @ hq) - 2 * (G.T @ ar)[:, None] * hb / rho[:, None])
        g -= W @ ((W.T @ g + g.T @ W) / 2)
        W = np.linalg.qr(W - lr * g / (np.linalg.norm(g) + 1e-30))[0].astype(np.float32)
    return (mu, *complete(P[:, :K0] @ W.astype(np.float64), cov_of(env, mu)))
