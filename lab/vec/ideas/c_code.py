"""Scout c's coder, shared by the c_* ideas (each one sets a CFG and changes one thing).

PCA basis as in the baseline. What differs is how the first level spends its bytes:

  level 1, every row    int8 codes of coordinates [0, h8)                      h8 bytes       (i8)
                        4-bit codes of [h8, m1), two a byte, one scale a row   (m1-h8)/2      (nibble)
                        the row's numbers, as bytes or float32                 see `numbers`  (meta)
  level 2, survivors    the low nibbles of [h8, m1) (the 4-bit code is the high half of an 8-bit
                        code), int8 codes of [m1, m2), their error norms and the new tail norm
  level 3, survivors    int8 codes of [m2, d); with m16 > 0 also one more byte for each of [0, m16),
                        m1 <= m16 <= m2: an int8 code of what the 8-bit code left, step = the row's
                        largest residual / 127 (block floating point again; it also repairs the
                        coordinates the band clipped). Bigger index, fewer fetches.

A stage mixes kinds, so it is declared as kind "meta" (price 1.0) with byte-equivalents
`sum(bytes of a kind * PRICE[kind])`; the split is in each idea's --note.

Why the bound holds. Split the coordinates read so far into groups g (one per code width) with
decoded values D_g, and let e_g = B_g - D_g. Then
    <A, B> = sum_g <A_g, D_g> + sum_g <A_g, e_g> + <A_rest, B_rest>
          <= known        + sum_g |A_g| |e_g|   + |A_rest| |B_rest|          (Cauchy-Schwarz per group)
and |q - x|^2 = |A|^2 + |B|^2 - 2 <A, B>. |e_g| and |B_rest| are computed at build from the true
row and stored; rounding them up and |B|^2 down (numbers="bytes") only lowers the bound. With
merge=True the int8 and nibble groups share one number:
    <A_8, e_8> + <A_4, e_4> <= sqrt(w2 |A_8|^2 + |A_4|^2) * sqrt(|e_8|^2 / w2 + |e_4|^2)
(Cauchy-Schwarz on the stacked vectors (w A_8, A_4) and (e_8 / w, e_4), any w > 0).
The scale per row changes D, never the inequality: the error is measured against what is decoded.

Inner loop of level 1 (NEON; AVX2 the same with vpdpbusd / vpmaddubsw):
    int8 part    per 16 bytes: load, sdot                       (as the baseline)
    nibble part  per 16 bytes: load, and 0x0f, ushr 4, sdot, sdot   (codes as odd integers 2c+1;
                 the +1 is a constant per query). One multiply by the row's scale at the end.
    numbers      one table lookup per byte (256 floats per query: 2|A_g| * table[code]), so the
                 bound stays a handful of scalar operations per row.
As in the baseline, the allowance for rounding the query's weights to int8 is left out.
"""
import numpy as np

from baseline import CLIP, pca, rotate
from hill import PRICE

DEFAULT = dict(
    h8=16, m1=176, m2=384, m16=0,
    numbers="bytes",  # "f32": 16 bytes a level as the baseline; "bytes": |B|^2 in 16 bits, the rest a byte each
    scale=True,       # one scale a row for the nibble band (a byte: 16 values would do)
    merge=True, w2=0.1,  # one weighted error norm for level 1 instead of one per width
    step4=0.335,      # 16-level uniform step in sigmas (Max's MSE-optimal for a Gaussian)
    tri=False,        # also the triangle form of the head bound, larger of the two (needs |D_head|^2: 2 bytes)
    split=0,          # this many bytes of the band hold a 5-bit and a 3-bit code (its first and last coordinates) instead of 4 + 4
    bn_bits=16,       # |B|^2; at 12 the row's 4-bit scale index shares its two bytes
)
STEP = {3: 0.586, 5: 0.188}  # Max's uniform steps for 8 and 32 levels
OMEGA = {3: 1.9, 4: 1.0, 5: 0.5}  # relative error of a width over that of 4 bits: the weights of the merged norm
GRID = np.geomspace(0.6, 1.5, 16)


def up(v, levels=256):
    """Each value replaced by the table entry at or above it (a byte per row, 256 floats per index)."""
    t = np.quantile(v, np.linspace(0, 1, levels))
    t[-1] = v.max()
    return t[np.searchsorted(t, v, side="left")]


def down(v, bits=16):
    """Each value rounded down to `bits` bits between the smallest and the largest."""
    lo, st = v.min(), max((v.max() - v.min()) / (2**bits - 1), 1e-300)
    return lo + np.floor((v - lo) / st) * st


def band_codes(z, lam, step, shift, scale):
    """Embedded code of the band's normalised coordinates z: per row a scale t, per coordinate an
    8-bit code with step t*step/shift whose high bits (all but log2 shift) are the level-1 code.
    Returns the two decodings (in sigmas)."""
    def both(t):
        s8 = t * step / shift
        c8 = np.clip(np.floor(z / s8), -128, 127)
        return (np.floor(c8 / shift) + 0.5) * shift * s8, (c8 + 0.5) * s8

    d4, d8 = both(1.0)
    if scale and z.shape[1]:
        best = ((z - d4) ** 2 * lam).sum(1)
        for t in GRID:
            c4, c8 = both(t)
            e = ((z - c4) ** 2 * lam).sum(1)
            m = e < best
            best[m], d4[m], d8[m] = e[m], c4[m], c8[m]
    return d4, d8


def prepare(env, cfg=None):
    c = {**DEFAULT, **(cfg or {})}
    h8, m1, m2, d = c["h8"], c["m1"], c["m2"], env.d
    mu, P, lam = pca(env.X)
    Y = rotate(env, mu, P)
    sig = np.sqrt(lam) + 1e-30
    step8 = sig * CLIP / 127
    D, D4 = np.empty_like(Y), np.empty((env.n, m1 - h8), dtype=np.float32)
    D16 = np.empty((env.n, c["m16"]), dtype=np.float32)
    bits = np.full(m1 - h8, 4)
    bits[: c["split"]], bits[m1 - h8 - c["split"] :] = 5, 3
    step, shift = np.array([{**STEP, 4: c["step4"]}[b] for b in bits]), 2.0 ** (8 - bits)
    omega = np.array([OMEGA[b] for b in bits])
    names = ("e8", "e4", "e4w", "e4r", "e2", "e3", "rho1", "rho2", "bn", "dn", "e16")
    num = {k: np.zeros(env.n) for k in names}
    nrm = lambda v: np.sqrt((v**2).sum(1))
    for i in range(0, env.n, 20_000):
        r = slice(i, i + 20_000)
        y = Y[r].astype(np.float64)
        d8 = (np.clip(np.round(y / step8), -127, 127) * step8).astype(np.float32)
        b4, b8 = band_codes(y[:, h8:m1] / sig[h8:m1], lam[h8:m1], step, shift, c["scale"])
        d4 = (b4 * sig[h8:m1]).astype(np.float32)
        d8[:, h8:m1] = b8 * sig[h8:m1]
        D[r], D4[r] = d8, d4
        e = y - d8  # errors against the float32 values the bound will use
        num["e8"][r], num["e4"][r], num["e4r"][r] = nrm(e[:, :h8]), nrm(y[:, h8:m1] - d4), nrm(e[:, h8:m1])
        num["e2"][r], num["e3"][r] = nrm(e[:, m1:m2]), nrm(e[:, m2:])
        num["e4w"][r] = np.sqrt(((y[:, h8:m1] - d4) ** 2 / omega).sum(1))
        num["rho1"][r], num["rho2"][r], num["bn"][r] = nrm(y[:, m1:]), nrm(y[:, m2:]), (y**2).sum(1)
        num["dn"][r] = (d8[:, :h8].astype(np.float64) ** 2).sum(1) + (d4.astype(np.float64) ** 2).sum(1)
        m16 = c["m16"]
        res = y[:, :m16] - d8[:, :m16]
        rs = np.abs(res).max(1, keepdims=True) / 127 + 1e-30 if m16 else 1.0
        D16[r] = d8[:, :m16] + np.round(res / rs) * rs
        num["e16"][r] = nrm(y[:, :m16] - D16[r])
    del Y
    num["e1w"] = np.sqrt(num["e8"] ** 2 / c["w2"] + num["e4w"] ** 2)
    if c["numbers"] == "bytes":
        for k in ("e8", "e4", "e4r", "e2", "e3", "rho1", "rho2", "e1w"):
            num[k] = up(num[k])
        num["bn"], num["dn"] = down(num["bn"], c["bn_bits"]), down(num["dn"])
    return dict(cfg=c, mu=mu, P=P, D=D, D4=D4, D16=D16, omega=omega, **num)


def stages(env, s, q):
    c = s["cfg"]
    h8, m1, m2, d = c["h8"], c["m1"], c["m2"], env.d
    A = (q.astype(np.float64) - s["mu"]) @ s["P"]
    A32, an, n = A.astype(np.float32), (A**2).sum(), lambda a, b: np.linalg.norm(A[a:b])
    mixed = 0 < h8 < m1
    if c["numbers"] == "f32":
        nb1, nb2, nb3 = 16, 16, 16
    else:  # |B|^2 2, tail 1, error 1 (2 if one per width), scale 1; level 2: errors of both parts, tail, the head's own if merged
        nb1 = 2 + 1 + (2 if mixed and not c["merge"] else 1) + (1 if c["scale"] and m1 > h8 and c["bn_bits"] > 12 else 0) + (2 if c["tri"] else 0)
        nb2 = 2 + (1 if m1 > h8 else 0) + (1 if mixed and c["merge"] else 0)
        nb3 = 1
    nib = (m1 - h8) / 2 * PRICE["nibble"]
    out = []
    # level 1
    known = s["D"][:, :h8] @ A32[:h8] + s["D4"] @ A32[h8:m1]
    if mixed and c["merge"]:
        slack = np.sqrt(c["w2"] * n(0, h8) ** 2 + (s["omega"] * A[h8:m1] ** 2).sum()) * s["e1w"]
    else:
        slack = n(0, h8) * s["e8"] + n(h8, m1) * s["e4"]
    lb = an + s["bn"] - 2 * (known + slack + n(m1, d) * s["rho1"]) - 1e-6
    if c["tri"]:  # |A_h - B_h| >= |A_h - D_h| - |e_h|, and |A_t - B_t| >= |A_t| - |B_t|; e1w >= |e_h| when w2 and the band's weights are <= 1 (so not with split)
        eh = s["e1w"] if mixed and c["merge"] else np.sqrt(s["e8"] ** 2 + s["e4"] ** 2)
        head = np.maximum(np.sqrt(np.maximum(n(0, m1) ** 2 - 2 * known + s["dn"], 0)) - eh, 0) ** 2
        lb = np.maximum(lb, head + np.maximum(n(m1, d) - s["rho1"], 0) ** 2 - 1e-6)
    out.append(("meta", h8 * PRICE["i8"] + nib + nb1, lb))
    # level 2: the band at 8 bits, [m1, m2) at int8
    known = s["D"][:, :m2] @ A32[:m2]
    slack = n(0, h8) * s["e8"] + n(h8, m1) * s["e4r"] + n(m1, m2) * s["e2"]
    out.append(("meta", nib + (m2 - m1) * PRICE["i8"] + nb2, an + s["bn"] - 2 * (known + slack + n(m2, d) * s["rho2"]) - 1e-6))
    # level 3
    m16 = c["m16"]
    if m16:  # [0, m16) with its residual byte (scale and error as floats), the rest as read: [m16, m2) is inside the e2 group, so e2 bounds its error
        known = s["D16"] @ A32[:m16] + s["D"][:, m16:] @ A32[m16:]
        slack = n(0, m16) * s["e16"] + n(m16, m2) * s["e2"]
        nb3 += 8 * PRICE["f32"]
    else:
        known = known + s["D"][:, m2:] @ A32[m2:]
    out.append(("meta", (m16 + d - m2) * PRICE["i8"] + nb3, an + s["bn"] - 2 * (known + slack + n(m2, d) * s["e3"]) - 1e-6))
    return out
