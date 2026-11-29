"""Shared by the b_ ideas: levels made of segments (start, end, bits), each with its own error norm.

    <A, B>  <=  sum over segments read ( <A_seg, decoded_seg> + |A_seg| * err_seg )  +  |A_rest| * rho

Proof. On a read segment B = decoded + E with |E| = err_seg stored; the unread rest has |B_rest| = rho
stored. Cauchy-Schwarz on each <A_seg, E_seg> and on <A_rest, B_rest> separately. (This is the support
function of a product of balls, so it is attained: nothing tighter follows from the same numbers.)
Stored numbers may be rounded: err and rho up, |B|^2 down; each only lowers the bound.

A segment read again at more bits replaces the earlier one. Codes: 8 bits as the baseline (clip 4
sigma), 4 bits uniform (15 levels, clip 2.5 sigma), 1 bit = sign, decoded to sqrt(2/pi) * sigma * sign.

Pricing: a level is one pass, so it is declared as one stage of kind i8 whose bytes are already
priced: 1 per 8-bit coordinate, 1.4/2 per 4-bit one, 2.0/8 per 1-bit one (hill.PRICE), plus `mb` bytes
per stored number (8 as the baseline's 16 for err and rho; 1 when `round_meta`, plus 2 once for |B|^2).

Inner loop: per row, one int8 dot product per 8-bit segment, a nibble-unpacked one per 4-bit segment, a
masked add (or 256-entry byte tables) per 1-bit segment; then `known + sum_c qn_c * err_c + qr * rho`
with the q-numbers computed once per query, and one compare.
"""
import numpy as np

from baseline import pca, rotate, CLIP

PER_DIM = {8: 1.0, 4: 1.4 / 2, 1: 2.0 / 8}
CLIP4, C1 = 2.5, np.sqrt(2 / np.pi)


def decode(y, sig, bits):
    """What a `bits`-bit code of y (per-coordinate scale sig) decodes to."""
    if bits == 1:
        return np.where(y >= 0, C1, -C1) * sig
    lv = 2 ** (bits - 1) - 1
    step = sig * (CLIP if bits == 8 else CLIP4) / lv + 1e-30
    return np.clip(np.round(y / step), -lv, lv) * step


def up(x, grid=255):
    """x rounded up to one of `grid` steps of its own maximum: what a one-byte number would hold."""
    m = x.max() + 1e-30
    return np.ceil(x / m * grid) / grid * m


def prepare(env, levels, round_meta=False, basis=None):
    """levels: per level, the segments (start, end, bits) it reads; after each level the read set is a prefix."""
    mu, P, lam = basis or pca(env.X)
    Y = rotate(env, mu, P)
    sig = np.sqrt(lam)
    bn = np.concatenate([(Y[i : i + 20_000].astype(np.float64) ** 2).sum(1) for i in range(0, env.n, 20_000)])
    if round_meta:  # two bytes, rounded down
        lo, hi = bn.min(), bn.max()
        bn = lo + np.floor((bn - lo) / (hi - lo) * 65535) / 65535 * (hi - lo)
    active, out, covered = [], [], 0
    for li, segs in enumerate(levels):
        new = []
        for a, b, bits in segs:
            assert all(b <= s["a"] or a >= s["b"] or (a <= s["a"] and s["b"] <= b) for s in active), "segments must nest"
            active = [s for s in active if not (a <= s["a"] and s["b"] <= b)]
            D, err = np.empty((env.n, b - a), dtype=np.float32), np.empty(env.n)
            for i in range(0, env.n, 20_000):
                y = Y[i : i + 20_000, a:b].astype(np.float64)
                d = decode(y, sig[a:b], bits)
                D[i : i + 20_000], err[i : i + 20_000] = d, np.sqrt(((y - d) ** 2).sum(1))
            new.append(dict(a=a, b=b, D=D, err=up(err) if round_meta else err, id=(li, a)))
            covered = max(covered, b)
        active = active + new
        assert sorted((s["a"], s["b"]) for s in active)[0][0] == 0 and sum(s["b"] - s["a"] for s in active) == covered, "read set must be a prefix"
        rho = np.concatenate([np.sqrt((Y[i : i + 20_000, covered:].astype(np.float64) ** 2).sum(1)) for i in range(0, env.n, 20_000)])
        numbers = len(new) + 1
        nbytes = sum((b - a) * PER_DIM[bits] for a, b, bits in segs) + (numbers + (2 if li == 0 else 0) if round_meta else 8 * numbers)
        out.append(dict(new=new, active=[s["id"] for s in active], rest=covered, rho=up(rho) if round_meta else rho, bytes=nbytes))
    return dict(mu=mu, P=P, lam=lam, Y=Y, bn=bn, levels=out)


def query(s, q):
    A = (q.astype(np.float64) - s["mu"]) @ s["P"]
    return A, (A**2).sum()


def stages(env, s, q):
    A, an = query(s, q)
    part, out, best = {}, [], -np.inf
    for lv in s["levels"]:
        for g in lv["new"]:
            Aseg = A[g["a"] : g["b"]]
            part[g["id"]] = g["D"] @ Aseg.astype(np.float32) + np.linalg.norm(Aseg) * g["err"]
        upper_ip = sum(part[i] for i in lv["active"]) + np.linalg.norm(A[lv["rest"] :]) * lv["rho"]
        best = np.maximum(best, an + s["bn"] - 2 * upper_ip - 1e-6)  # every earlier bound still holds
        out.append(("i8", lv["bytes"], best))
    return out


BASE = [[(0, 128, 8)], [(128, 256, 8)], [(256, 512, 8)], [(512, 768, 8)]]


def demo():
    """Self-check: configured as the baseline, the bounds are the baseline's. Run from the worktree root:
    .venv/bin/python -I -c "import sys; sys.path[:0] = ['lab/vec', 'lab/vec/ideas']; import b_lib; b_lib.demo()"
    """
    import baseline
    from hill import Env

    env = Env("cohere-100k")
    q = env.ds.queries[0]
    ours, theirs = stages(env, prepare(env, BASE), q), baseline.stages(env, baseline.prepare(env), q)
    for (_, b1, l1), (_, b2, l2) in zip(ours, theirs):
        assert b1 == b2 and np.abs(l1 - l2).max() < 1e-5, (b1, b2, np.abs(l1 - l2).max())
    print("b_lib matches baseline")

