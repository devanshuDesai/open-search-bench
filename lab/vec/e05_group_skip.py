"""E05: can whole groups of rows be calipers out without reading them?

Rows are grouped by k-means on the 128 leading PCA coordinates (groups of about 16, 64, 256 rows).
A group keeps a summary: its centre on those coordinates, and either its radius there (ball) or a
per-coordinate box, the largest tail norm among its rows, and the smallest |row|^2. For a query,
no row of the group can be nearer than

    |A|^2 + min|B|^2 - 2 (best <A_lead, B_lead> over the summary + |A_rest| * max tail norm)

and the group is skipped if that is above the 10th-nearest distance (the true one: the best bar a
scan could ever have). Reported: the share of groups and rows skipped, and how far the rest are
from being skipped (the bound as a share of the bar; 1.0 would skip).

Usage: python -I lab/vec/e05_group_skip.py cohere-100k        (about 300 MB)
"""
import sys

import faiss
import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import ROOT, Dataset, log

M = 128


def main():
    ds = Dataset(sys.argv[1])
    kd = ROOT / ds.name / "kernel"
    Y = np.memmap(kd / "y.f32", dtype=np.float32, mode="r", shape=(ds.n, ds.d))  # rotated, centred rows
    Q = np.fromfile(kd / "yq.f32", dtype=np.float32).reshape(-1, ds.d)[:200].astype(np.float64)
    lead = np.ascontiguousarray(Y[:, :M])
    b2 = np.concatenate([(np.asarray(Y[s : s + 20_000], dtype=np.float64) ** 2).sum(1) for s in range(0, ds.n, 20_000)])
    tail = np.sqrt(np.maximum(b2 - (lead.astype(np.float64) ** 2).sum(1), 0))
    # the bar: each query's true 10th-nearest squared distance in this space (centring and rotation keep distances)
    an, a_lead, a_rest = (Q**2).sum(1), Q[:, :M], np.sqrt((Q[:, M:] ** 2).sum(1))
    tau = np.empty(len(Q))
    for i, q in enumerate(Q):
        d2 = np.concatenate([((np.asarray(Y[s : s + 20_000], dtype=np.float64) - q) ** 2).sum(1) for s in range(0, ds.n, 20_000)])
        tau[i] = np.partition(d2, 9)[9]
    for size in (16, 64, 256):
        groups = ds.n // size
        km = faiss.Kmeans(M, groups, niter=8, seed=3, max_points_per_centroid=64)
        km.train(lead[:: max(1, ds.n // (64 * groups))])
        g = km.index.search(lead, 1)[1][:, 0]
        count = np.bincount(g, minlength=groups)
        centre = np.zeros((groups, M))
        np.add.at(centre, g, lead)
        centre /= np.maximum(count, 1)[:, None]
        radius, maxtail, minb2 = np.zeros(groups), np.zeros(groups), np.full(groups, np.inf)
        np.maximum.at(radius, g, np.sqrt(((lead - centre[g]) ** 2).sum(1)))
        np.maximum.at(maxtail, g, tail)
        np.minimum.at(minb2, g, b2)
        lo, hi = np.full((groups, M), np.inf), np.full((groups, M), -np.inf)
        np.minimum.at(lo, g, lead)
        np.maximum.at(hi, g, lead)
        live = count > 0
        for name in ("ball", "box"):
            skipped_groups = skipped_rows = 0
            nearness = []
            for i in range(len(Q)):
                if name == "ball":
                    best = centre @ a_lead[i] + np.linalg.norm(a_lead[i]) * radius
                else:
                    best = np.maximum(lo * a_lead[i], hi * a_lead[i]).sum(1)  # the most <A_lead, B_lead> can be inside the box
                bound = an[i] + minb2 - 2 * (best + a_rest[i] * maxtail)
                out = live & (bound > tau[i])
                skipped_groups += out.sum()
                skipped_rows += count[out].sum()
                nearness.append(np.median(bound[live] / tau[i]))
            log("e05_group_skip", ds.name, rows_per_group=size, summary=name, groups_skipped=f"{skipped_groups / (len(Q) * live.sum()):.4f}",
                rows_skipped=f"{skipped_rows / (len(Q) * ds.n):.4f}", median_bound_over_bar=f"{np.median(nearness):.3f}", summary_bytes=M + 12 if name == "ball" else 2 * M + 8)


if __name__ == "__main__":
    main()
