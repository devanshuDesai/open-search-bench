"""A certificate that can fail only like a hash collision: deterministic int8 head, sign-coded
randomly rotated block behind it, Cauchy-Schwarz on what is left.

Layout (PCA coordinates, as the baseline): [0, p) int8 codes; [p, p+m) the *block*; [p+m, d) the
remainder. At build time a Haar-random orthogonal m x m matrix Q is drawn once (independent of data
and queries) and for every row the block b is stored as: x = code(Q b / |b|) (1 bit a coordinate:
its signs), c = cos(x, Q b), |b|, and the norm of the remainder. Later levels are deterministic int8
levels as in the baseline. Default: p = 64, m = 256, later levels 192, 192, 320, delta = 2^-64 a pair:
440.16 / 232.05 (baseline 506.24 / 255.64). Other deltas and layouts: the p_*.py files next to this.

THE THEOREM (per pair; proof in research/vec/notes/15-probabilistic.md, section 2)
  Let o, u be any two unit vectors of R^m, m >= 4, rho = <o, u>, and Q Haar on O(m), independent of
  (o, u). Let x be ANY unit vector that is a function of Q o alone (and of independent coins), with
  c = <x, Q o> > 0, and est = <x, Q u> / c. Then
      est = rho + sqrt(1 - rho^2) * (sqrt(1 - c^2) / c) * U,                       (RaBitQ, eq. 12)
  where, conditionally on Q o (so on x and c), U is distributed as one coordinate of a uniform point
  on the unit sphere of R^(m-1): density (1-u^2)^((m-4)/2) / B(1/2, (m-2)/2) on [-1, 1]
  (U^2 ~ Beta(1/2, (m-2)/2), the law PQR-Search uses). For 0 < t < 1, bounding the integrand's
  1 <= u/t,
      P[U <= -t] = P[U >= t] <= (1-t^2)^((m-2)/2) / ( t (m-2) B(1/2, (m-2)/2) ) =: T_m(t)   (exact
  integral of u f(u) / t; also <= exp(-(m-1) t^2 / 2), the classical cap bound, which is looser).
  So with probability >= 1 - T_m(t) over Q:  rho - s sqrt(1-rho^2) <= est with s = t sqrt(1-c^2)/c,
  and solving for the largest such rho,
      rho <= R(est, s) = (est + s sqrt(1 + s^2 - est^2)) / (1 + s^2)   if est < 1, else 1.
  t = t(m, delta) is the root of T_m(t) = delta (bisection on lgamma/log1p; no incomplete beta
  needed, no fitted constant). delta is per (query, row) pair and one-sided. Only a wrongly pruned
  TRUE neighbour is an error, so a query fails with probability <= k * delta (k = 10).

  No assumption on the data or the query beyond independence from Q. What breaks it: a query built
  with knowledge of Q or of the stored codes (the error can then be 1/t, ~1.9 times, what the bound
  allows); a structured "fast" rotation instead of Haar (no such theorem at this confidence); a
  codebook trained on the rotated rows. The scorer's check (no bound above the truth on ~1e7 pairs)
  is a sanity check here, not the proof. numpy's generator and QR are enough for the scores; the
  letter of the theorem wants a cryptographic generator and Stewart's Householder form (note, 2.5).

Options of make(): bits (1; 2-4 = grid code; "jl<r>" = r exact projections), where (1 = block in the
first pass; 2 = block as a stage of its own after the head), law ("beta" = the theorem; "seed" = the
assignment's looser sketch, for comparison), lut (charge the 8-bit table rounding), rest (later levels).

Bound of the first stage, with A the rotated query, B the row, z = Q A_block:
    <A,B> <= <A_head, decoded> + |A_head| err + |A_block| |B_block| R(est, s) + |A_rem| |B_rem|
    est = (<x, z> + lut) / (|x| |z| c)
`lut` is the worst case of rounding the query-side table of a FastScan kernel up to 8 bits (one
16-entry table per 4 sign bits, m/4 lookups a row), so the stage is honest about how it would run.

Inner loop of stage 1 (one dense pass): int8 dot over p codes (as today) + m/4 nibble lookups
(pshufb / tbl, 32 a instruction) accumulated in u16; then per row est, one sqrt, the bound, the
compare. The query pays one m x m matrix-vector product, once. Declared as ONE stage in
byte-equivalents at the scorer's own prices (int8 and per-row numbers 1.0, sign bits 2.0 a byte),
kind "meta": the scorer has no mixed kind. If the bit pass had to be a separate dense sweep, add
one DENSE (240 / 60) to the scores.

Per-row numbers read by stage 1: the baseline's 16 bytes (err, remainder norm) + 8 (block norm, c).
Whole index: the baseline's (d int8 + 16 a level + |B|^2) + m/8 + 8 bytes a row.
"""
from math import lgamma, log, log1p, sqrt

import numpy as np

from baseline import CLIP, pca, rotate
from hill import PRICE

CFG = dict(p=64, m=256, rest=(192, 192, 320), log2_delta=-64, bits=1, lut=True, seed=20261127, where=1, law="beta")
_cache = {}


def haar(n, rng):
    """Haar orthogonal matrix: QR of a Gaussian matrix, columns re-signed by diag(R) (Mezzadri 2007)."""
    q, r = np.linalg.qr(rng.standard_normal((n, n)))
    return q * np.sign(np.diag(r))


def tail_t(m, log_delta, law="beta"):
    """Smallest t with T_m(t) <= delta: P[one coordinate of a uniform unit vector of R^(m-1) >= t] <= delta.
    law="seed": the assignment's sketch instead, two-sided cap bound 2 exp(-(m-1) t^2 / 2) = delta (for comparison)."""
    if law == "seed":
        return min(1.0, sqrt(2 * (log(2) - log_delta) / (m - 1)))
    lb = lgamma(0.5) + lgamma((m - 2) / 2) - lgamma((m - 1) / 2)
    lo, hi = 1e-12, 1 - 1e-12
    for _ in range(80):  # log T is decreasing in t
        t = (lo + hi) / 2
        if (m - 2) / 2 * log1p(-t * t) - log(t * (m - 2)) - lb <= log_delta:
            hi = t
        else:
            lo = t
    return hi


def cos_upper(est, s):
    """Largest rho in [-1, 1] with rho - s*sqrt(1-rho^2) <= est."""
    return np.where(est < 1, (est + s * np.sqrt(np.maximum(1 + s * s - est * est, 0))) / (1 + s * s), 1.0)


def encode(Z, bits):
    """Code of each row of Z (already rotated): levels as float32 (what the kernel's tables index), and its norm.
    bits=1: signs. bits=2..4: uniform mid-rise grid, per-row step chosen from a few to maximise the cosine.
    bits='jl<r>': the first r coordinates themselves (a Johnson-Lindenstrauss sketch, idealised as exact)."""
    if isinstance(bits, str):
        S = np.ascontiguousarray(Z[:, : int(bits[2:])])
        return S, np.linalg.norm(S, axis=1).astype(np.float64)
    if bits == 1:
        return np.where(Z >= 0, np.float32(1), np.float32(-1)), np.full(len(Z), sqrt(Z.shape[1]))
    top, rms = (2**bits - 1) / 2, np.sqrt((Z.astype(np.float64) ** 2).mean(1, keepdims=True))
    best, bc = None, np.full(len(Z), -1.0)
    for f in np.linspace(1.2, 3.6, 9) / top:  # step = f * rms
        x = np.clip(np.floor(Z / (f * rms)) + 0.5, -top, top).astype(np.float32)
        c = (x * Z).sum(1) / np.linalg.norm(x, axis=1)
        best = x if best is None else np.where((c > bc)[:, None], x, best)
        bc = np.maximum(bc, c)
    return best, np.linalg.norm(best, axis=1).astype(np.float64)


def base(env):
    """PCA, rotated rows and their int8 decoding: the baseline's, cached for the process."""
    if env.ds.name not in _cache:
        mu, P, lam = pca(env.X)
        Y = rotate(env, mu, P)
        step = (np.sqrt(lam) * CLIP / 127 + 1e-30).astype(np.float32)
        D = np.empty_like(Y)
        for i in range(0, env.n, 20_000):
            D[i : i + 20_000] = np.clip(np.round(Y[i : i + 20_000] / step), -127, 127) * step
        _cache[env.ds.name] = (mu, P, Y, D)
    return _cache[env.ds.name]


def norms(M, cuts, minus=None):
    """Per row, the norm of M (- minus) between consecutive cuts (float64, in chunks)."""
    out = np.empty((len(M), len(cuts) - 1))
    for i in range(0, len(M), 10_000):
        x = M[i : i + 10_000].astype(np.float64) - (0 if minus is None else minus[i : i + 10_000])
        c2 = np.concatenate([np.zeros((len(x), 1)), np.cumsum(x**2, 1)], 1)
        out[i : i + 10_000] = np.sqrt(np.maximum(c2[:, cuts[1:]] - c2[:, cuts[:-1]], 0))
    return out


def make(**kw):
    cfg = dict(CFG, **kw)
    p, m, bits = cfg["p"], cfg["m"], cfg["bits"]
    levels = ((p,) if p else ()) + tuple(cfg["rest"])
    ends = np.cumsum(levels)
    starts = ends - np.array(levels)

    def prepare(env):
        mu, P, Y, D = base(env)
        assert ends[-1] == env.d and p + m <= env.d
        cuts = [0, *ends]
        err = norms(Y, cuts, D)
        tail = np.sqrt(np.maximum(np.cumsum(norms(Y, cuts)[:, ::-1] ** 2, 1)[:, ::-1], 0))  # tail[:, i] = |B[starts_i:]|
        s = dict(mu=mu, P=P, D=D, err=err, tail=tail, bn=tail[:, 0] ** 2, cfg=cfg)
        if m:
            Q = haar(m, np.random.default_rng(cfg["seed"]))
            Z = np.empty((env.n, m), dtype=np.float32)
            for i in range(0, env.n, 20_000):
                Z[i : i + 20_000] = Y[i : i + 20_000, p : p + m].astype(np.float64) @ Q.T
            S, xn = encode(Z, bits)
            zn = np.sqrt(np.einsum("ij,ij->i", Z, Z, dtype=np.float64))
            c = np.einsum("ij,ij->i", S, Z[:, : S.shape[1]], dtype=np.float64) / (xn * zn)
            del Z
            s.update(Q=Q, S=S, xn=xn, c=c, kap=np.sqrt(np.maximum(1 - c * c, 0)) / c, rhoB=zn,
                     rhoR=norms(Y, [0, p + m, env.d])[:, 1], t=tail_t(m, cfg["log2_delta"] * log(2), cfg["law"]))
        return s

    def block_ub(s, A):
        """Upper bound on <A[p:], B[p:]> from the block's code (probabilistic) and the remainder's norm."""
        z = s["Q"] @ A[p : p + m]
        dot = (s["S"] @ z[: s["S"].shape[1]].astype(np.float32)).astype(np.float64)
        if cfg["lut"] and not isinstance(bits, str):  # 8-bit tables rounded up: at most one step a lookup
            g, top = 4 // bits, 1.0 if bits == 1 else (2**bits - 1) / 2
            dot += (m // g) * 2 * top * np.abs(z).reshape(-1, g).sum(1).max() / 255
        est = dot / (s["xn"] * np.linalg.norm(z) * s["c"])
        r = cos_upper(est, s["t"] * s["kap"]) if cfg["law"] == "beta" else np.minimum(est + s["t"] * s["kap"], 1)
        r = np.nan_to_num(r, nan=1.0)  # a zero block proves nothing
        return np.linalg.norm(z) * s["rhoB"] * r + np.linalg.norm(A[p + m :]) * s["rhoR"]

    def stages(env, s, q):
        A = (q.astype(np.float64) - s["mu"]) @ s["P"]
        an, known, out = (A**2).sum(), np.zeros(env.n), []
        code_bytes = (m * bits / 8 if not isinstance(bits, str) else 0) * PRICE["bit"] + (int(bits[2:]) if isinstance(bits, str) else 0) + 8
        if m and not p:  # no head: the block is the whole first stage (16 bytes: |B|^2, block and remainder norms, c)
            out.append(("meta", code_bytes + 8, an + s["bn"] - 2 * block_ub(s, A) - 1e-6))
        for i, (a, b) in enumerate(zip(starts, ends)):
            known = known + s["D"][:, a:b] @ A[a:b].astype(np.float32) + np.linalg.norm(A[a:b]) * s["err"][:, i]
            ub = known + np.linalg.norm(A[b:]) * (s["tail"][:, i + 1] if i + 1 < len(ends) else 0)
            if m and p and i == 0 and cfg["where"] == 1:  # head and block in one pass
                out.append(("meta", (b - a) + 16 + code_bytes, an + s["bn"] - 2 * (known + block_ub(s, A)) - 1e-6))
                continue
            out.append(("i8", (b - a) + 16, an + s["bn"] - 2 * ub - 1e-6))
            if m and p and i == 0 and cfg["where"] == 2:  # the block as a second stage of its own
                out.append(("meta", code_bytes, an + s["bn"] - 2 * (known + block_ub(s, A)) - 1e-6))
        return out

    return prepare, stages


prepare, stages = make()
