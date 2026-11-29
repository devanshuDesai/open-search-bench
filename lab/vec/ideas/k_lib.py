"""Approximate mode only (score with --probes): a calibrated cascade whose first level is a sketch.

Everything is on residuals: r = row - its list's centre, a = query - that centre (both in the PCA
basis), so |q - x|^2 = |a|^2 + |r|^2 - 2<a, r>, and a scan that works list by list has `a` for free.

Level 1, read for every row (h8 + m/8 + 4 bytes, 5 with beta; priced h8 + 2 * m/8 + 4 or 5):
  - h8 int8 codes of the first h8 residual coordinates;
  - m sign bits of the next m coordinates after a fixed Haar rotation Q (RaBitQ's code), with the
    row's gain G = |u|^2 / |u|_1 so that  <a_blk, r_blk> ~ G * <signs, Q a_blk>;
  - |r|^2 (16 bits), G (8 bits), REM = |r beyond the sketch| (8 bits); with beta a fifth byte, REM / |r_hb|.
  centre:  e = |a|^2 + |r|^2 - 2 * ip * (1 + beta * fac),   ip = head + block estimate,
           fac = |a_rem| REM / (|a_hb| |r_hb|): the unread remainder is credited with beta times
           the cosine seen so far (true neighbours agree with the query in every band);
  slack:   z1 * 2|a_blk| kappa G  (one sd of the sign estimate, z1 = 1 by design)
         + z  * 2|a_rem| REM      (z calibrated).            A row is alive iff e - slack <= tau.
Later levels (the exact index's int8 codes, read only by survivors): coordinates [0, k) known,
  e = |a|^2 + |r|^2 - 2<a_head, decoded - c_head>,  slack = z_k * 2|a_tail||r_tail|; at k = d the
  slack is z_d * 2|a| * |code error|.

None of this is a proof. What is promised instead (conformal risk control, Angelopoulos et al.
2024): rows stand in for queries. A first batch of sampled rows (a quarter) fixes beta (least
squares on their true neighbours) and, per level, the curve of what their neighbours needed. One
knob lam then moves every level's z along its curve (level 1 spends 0.9 lam, each later level
0.05 lam), and a second, disjoint batch of n rows picks the largest
lam with  (neighbours the whole cascade loses) / (10 n) <= (alpha (n + 1) - 1) / n.  For a query
exchangeable with the rows, E[share of its 10 nearest dismissed] <= alpha. Thresholds are the
exact 10th-nearest over the whole table (each row's own copy excluded), so no probe count is
assumed. What breaks it: queries unlike the rows (another model, another domain, adversarial).

Inner loop of level 1 (one dense sweep, list by list): an int8 dot over h8 bytes with the list's
query weights, a sign dot over m bits (popcount form, or m/4 nibble lookups), then
e, slack, compare: a handful of multiply-adds on per-list scalars, no square root, no division
(fac is the fifth stored byte times a per-list scalar; the simulation recomputes it from REM and
|r|^2, and the byte is charged whenever beta is not 0). Per list the query pays |a|^2 and two short differences (the rotated centre is stored per
list). Declared as one stage of kind "meta" in byte-equivalents at the scorer's prices (int8 and
per-row numbers 1.0, sign bits 2.0 a byte): the scorer has no mixed kind. If the bit pass had to be
its own sweep, add one DENSE (240 / 60).

Index size: the exact index (d int8 + 16 a level) + h8 + m/8 + 4 (or 5) bytes a row.
"""
import numpy as np

from baseline import CLIP, pca, rotate

CFG = dict(h8=16, m=128, basis="pca", beta="fit", alpha=0.001, ncal=8000, spend=(0.05, 0.05), cuts=(256, 768), z1=1.0, seed=20261128, shape="cos", centre=True)

FAC_CAP = 4.0  # fac is a stored byte times a per-list scalar; the cap is the byte's range


def _chunks(n, c=20_000):
    return [(i, min(i + c, n)) for i in range(0, n, c)]


def _stored(x, bits):
    """x as the index would hold it: an unsigned integer of `bits` on a linear grid between its extremes."""
    lo, hi, k = x.min(), x.max(), 2**bits - 1
    return np.round((x - lo) / (hi - lo + 1e-30) * k) / k * (hi - lo) + lo


def _level1(s, A, rows=slice(None)):
    """Level 1 for the given rows: |a|^2 + |r|^2, the estimated <a, r> over head and block, fac, and the two slack scales."""
    h8, C, la = s["cfg"]["h8"], s["C"], s["assign"][rows]
    Aw = A @ s["W"]  # the query in the sketch's basis
    a2 = ((A - C) ** 2).sum(1)  # per list
    ahb2, ablk2 = ((Aw - s["Cw"]) ** 2).sum(1), ((Aw[h8:] - s["Cw"][:, h8:]) ** 2).sum(1)
    arem = np.sqrt(np.maximum(a2 - ahb2, 0))
    rn, G, REM = s["rn"][rows], s["G"][rows], s["REM"][rows]
    # <a_head, code> and <signs, Q a_blk>: the query's part minus the centre's part (hc, sc: constants of the row, a simulation shortcut for per-list weights)
    ip = s["H8"][rows] @ Aw[:h8].astype(np.float32) - s["hc"][rows] + G * (s["S"][rows] @ (s["Q"] @ Aw[h8:]).astype(np.float32) - s["sc"][rows])
    fac = np.minimum(arem[la] * REM / np.sqrt(np.maximum(ahb2[la] * (rn - REM**2), 1e-30)), FAC_CAP)
    w2 = 2 * arem[la] * REM
    if s["cfg"]["shape"] == "var":  # the per-query sd of the remainder's inner product (BSA, MRQ, SAQ): no per-row number in the slack
        w2 = 2 * np.sqrt((((A - C) ** 2) @ s["vrem"]))[la]
    return a2[la] + rn, ip, fac, 2 * np.sqrt(ablk2[la]) * s["kappa"] * G, w2


def _later(s, A, rows=slice(None)):
    """Later levels for the given rows: (centre, slack scale) once coordinates [0, k) are read, for each cut k."""
    C, la, d = s["C"], s["assign"][rows], len(A)
    a2 = ((A - C) ** 2).sum(1)
    out, ip, prev = [], 0.0, 0
    for i, k in enumerate(s["cuts"]):
        ip = ip + s["D"][rows, prev:k] @ A[prev:k].astype(np.float32)
        head = ip - s["dc"][rows, i] - (C[:, :k] @ A[:k])[la] + s["cc"][la, i]  # <a_head, decoded - c_head>
        at = np.sqrt(a2) if k == d else np.sqrt(((A[k:] - C[:, k:]) ** 2).sum(1))
        out.append((a2[la] + s["rn"][rows] - 2 * head, 2 * at[la] * s["rt"][rows, i]))
        prev = k
    return out


def _calibrate(s, env, k=10):
    """Rows as queries. First quarter: beta and the later levels' z. The rest: level 1's z by conformal risk control on the whole cascade."""
    cfg, n, D = s["cfg"], env.n, s["D"]
    bn = np.concatenate([(D[i:j].astype(np.float64) ** 2).sum(1) for i, j in _chunks(n)]).astype(np.float32)
    ids = np.random.default_rng(cfg["seed"] + 1).choice(n, cfg["ncal"], replace=False)
    L1, LL, D2 = [], [], []  # per query: level-1 pieces, later-level centres and scales, true distances of its k neighbours
    for c in range(0, len(ids), 100):
        qs = ids[c : c + 100]
        d2 = D @ D[qs].T  # candidates on the decoded codes (the rotated rows themselves are gone by now) ...
        d2 *= -2
        d2 += bn[:, None]
        d2[qs, np.arange(len(qs))] = np.inf  # the row's own copy is not its neighbour
        cand = np.sort(np.argpartition(d2, 4 * k, axis=0)[: 4 * k], axis=0)
        del d2
        for t, qi in enumerate(qs):
            x = np.asarray(env.X[qi], dtype=np.float64)
            true = ((np.asarray(env.X[cand[:, t]], dtype=np.float64) - x) ** 2).sum(1)  # ... re-ranked exactly on the raw rows
            top = np.argsort(true)[:k]
            A, rows = (x - s["mu"]) @ s["P"], cand[top, t]
            D2.append(true[top])
            L1.append(np.stack(_level1(s, A, rows)))
            LL.append(np.stack([np.stack(v) for v in _later(s, A, rows)]))
    L1, LL, D2 = np.stack(L1), np.stack(LL), np.stack(D2)  # queries x 5 x k, queries x levels x 2 x k, queries x k
    tau = D2.max(1, keepdims=True)
    base, ip, fac, w1, w2 = (L1[:, i] for i in range(5))
    fit = np.arange(len(ids)) < len(ids) // 4
    if cfg["beta"] == "fit":  # least squares through the origin, on the first batch's neighbours: (true <a, r>) - ip ~ beta * ip * fac
        x, y = (ip * fac)[fit].ravel(), ((base - D2) / 2 - ip)[fit].ravel()
        s["beta"] = float((x * y).sum() / (x * x).sum())
    need = np.concatenate([((base - 2 * ip * (1 + s["beta"] * fac) - tau - cfg["z1"] * w1) / np.maximum(w2, 1e-30))[:, None],
                           (LL[:, :, 0] - tau[:, None]) / np.maximum(LL[:, :, 1], 1e-30)], 1)  # queries x levels x k: the z each neighbour needs at each level
    # One knob, lam: level i's z is the first batch's quantile at 1 - share_i * lam. Level 1 gets nearly all of it: that is where slack
    # costs survivors; the later levels' curves are flat (measured: the last level passes 10.35 rows at kept 0.998 and 10.46 at 0.9997).
    # All z shrink as lam grows, so the cascade's loss on the second batch is monotone in lam, and conformal risk control picks the largest lam it allows.
    L = need.shape[1]
    share = np.array([1 - cfg["spend"][0] * (L - 2) - cfg["spend"][1]] + [cfg["spend"][0]] * (L - 2) + [cfg["spend"][1]])
    desc = np.sort(need[fit].transpose(1, 0, 2).reshape(L, -1), 1)[:, ::-1]
    cal = ~fit
    allowed = int(np.floor(k * (cfg["alpha"] * (cal.sum() + 1) - 1) + 1e-9))  # lost neighbours the second batch may show
    for lam in np.linspace(4 * cfg["alpha"], 0, 801):
        z = desc[np.arange(L), np.minimum((share * lam * desc.shape[1]).astype(int), desc.shape[1] - 1)]
        lost = int((need[cal] > z[None, :, None]).any(1).sum())
        if lost <= allowed:
            break
    s["z"] = [float(v) for v in z]
    s["cal"] = dict(beta=s["beta"], z=s["z"], lam=float(lam), n=int(cal.sum()), lost=lost, allowed=allowed, lost_by_level=(need[cal] > z[None, :, None]).sum((0, 2)).tolist())
    print("k_lib calibration:", {a: (np.round(b, 4).tolist() if not isinstance(b, int) else b) for a, b in s["cal"].items()}, flush=True)


def prepare(env, cfg=None):
    cfg = {**CFG, **(cfg or {})}
    n, d, h8, m = env.n, env.d, cfg["h8"], cfg["m"]
    b = h8 + m
    mu, P, lam = pca(env.X)
    Y = rotate(env, mu, P)
    assign, cent = env.lists()
    C = ((cent.astype(np.float64) - mu) @ P).astype(np.float32)
    if not cfg["centre"]:  # the raw form: every centre at the origin, so r is the row and a the query
        C[:] = 0
    if cfg["basis"] == "respca":  # the sketch's own basis: principal directions of the residuals (within-list covariance)
        cov = np.zeros((d, d))
        for i, j in _chunks(n, 5000):
            r = Y[i:j].astype(np.float64) - C[assign[i:j]]
            cov += r.T @ r
        w, V = np.linalg.eigh(cov / n)
        W = V[:, np.argsort(w)[::-1][:b]]
    else:
        W = np.eye(d, b)
    Q = np.linalg.qr(np.random.default_rng(cfg["seed"]).standard_normal((m, m)))[0].astype(np.float32) if m else np.zeros((0, 0), np.float32)  # Haar, independent of the data
    step = (np.sqrt(lam) * CLIP / 127 + 1e-30).astype(np.float32)
    cuts = np.array(cfg["cuts"])
    T = np.empty((n, b), np.float32)
    rn, rt, dc, vres = np.empty(n), np.empty((n, len(cuts))), np.empty((n, len(cuts)), np.float32), np.zeros(d)
    for i, j in _chunks(n, 5000):
        y, c = Y[i:j].astype(np.float64), C[assign[i:j]].astype(np.float64)
        r, dd = y - c, np.clip(np.round(y / step), -127, 127) * step
        T[i:j], rn[i:j] = r @ W, (r**2).sum(1)
        vres += (r**2).sum(0)
        rt[i:j] = np.stack([np.sqrt(((y - dd) ** 2).sum(1)) if k == d else np.sqrt((r[:, k:] ** 2).sum(1)) for k in cuts], 1)  # tail norm; at the last level the norm of what the code got wrong
        dc[i:j] = np.stack([(c[:, :k] * dd[:, :k]).sum(1) for k in cuts], 1)
        Y[i:j] = dd  # from here on Y holds what the int8 codes decode to
    D = Y
    # the sketch
    Cw = C.astype(np.float64) @ W
    QC = Cw[:, h8:] @ Q.T.astype(np.float64)
    step8 = T[:, :h8].std(0) * 4 / 127 + 1e-30
    H8 = (np.clip(np.round(T[:, :h8] / step8), -127, 127) * step8).astype(np.float32)
    S, l1, un2, hc, sc = np.empty((n, m), np.float32), np.empty(n), np.empty(n), np.empty(n), np.empty(n)
    for i, j in _chunks(n, 5000):
        U = (T[i:j, h8:] @ Q.T).astype(np.float64)
        S[i:j], l1[i:j], un2[i:j] = np.where(U >= 0, 1, -1), np.abs(U).sum(1), (U**2).sum(1)
        hc[i:j], sc[i:j] = (H8[i:j] * Cw[assign[i:j], :h8]).sum(1), (S[i:j] * QC[assign[i:j]]).sum(1)
    cq = l1 / np.sqrt(np.maximum(m * un2, 1e-30))  # cosine between a block and its sign code
    kappa = float(np.median(np.sqrt(np.maximum(1 - cq**2, 0))) * np.sqrt(m / max(m - 1, 1))) if m else 0.0
    G = _stored(un2 / np.maximum(l1, 1e-30), 8) if m else np.zeros(n)
    rem = np.sqrt(np.maximum(rn - (T.astype(np.float64) ** 2).sum(1), 0))
    rn = _stored(rn, 16)
    REM = np.minimum(_stored(rem, 8), np.sqrt(rn))
    vrem = vres / n  # per-coordinate residual variance of what the sketch does not cover (shape "var" only, PCA basis only)
    vrem[:b] = 0
    s = dict(cfg=cfg, mu=mu, P=P, C=C, Cw=Cw, W=W, Q=Q, assign=assign, D=D, rn=rn, rt=rt, dc=dc, cuts=cuts, H8=H8, S=S, G=G, REM=REM, kappa=kappa, vrem=vrem,
             cc=np.stack([(C[:, :k].astype(np.float64) ** 2).sum(1) for k in cuts], 1),
             hc=hc, sc=sc,
             beta=0.0 if cfg["beta"] == "fit" else float(cfg["beta"]), bytes1=h8 + 2.0 * m / 8 + 4 + (cfg["beta"] != 0.0))
    _calibrate(s, env)
    return s


def stages(env, s, q):
    A = (q.astype(np.float64) - s["mu"]) @ s["P"]
    base, ip, fac, w1, w2 = _level1(s, A)
    out, prev = [("meta", s["bytes1"], base - 2 * ip * (1 + s["beta"] * fac) - s["cfg"]["z1"] * w1 - s["z"][0] * w2)], 0
    for (e, w), k, z in zip(_later(s, A), s["cuts"], s["z"][1:]):
        out.append(("i8", int(k - prev) + 16, e - z * w))
        prev = k
    return out
