"""If rows are put on shards by topic, how many shards must a search ask? (Cohere 1M, no database.)

A search over rows spread by id must ask every shard. Here the rows are first cut into CELLS small groups by k-means
(on a sample), and the groups are packed into S shards of about equal size, near groups together. A search ranks the
groups by its distance to their centers, and asks the shards that hold the nearest m groups. The recall printed is the
share of the true 10 nearest that lie on an asked shard: the most that a search of those shards can find. The file
topic-<S>.npz keeps the plan for shardscale.py.

    python -I lab/vec/topicshards.py
"""
import os, sys, time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Dataset

CELLS = int(os.environ.get("CELLS", "1024"))
OUT = Path(os.environ.get("OUT", "/dev/shm/topic"))
SLACK = 1.05  # a shard holds at most this many times its fair share of the rows


def unit(x):
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-12)


def nearest(x, c, step=50_000):
    return np.concatenate([np.argmax(np.asarray(x[i:i + step]) @ c.T, 1) for i in range(0, len(x), step)])


def kmeans(x, k, rounds, rng):
    c = x[rng.choice(len(x), k, replace=False)].copy()
    for _ in range(rounds):
        a = nearest(x, c)
        n = np.bincount(a, minlength=k)
        s = np.zeros_like(c)
        np.add.at(s, a, x)
        c = np.where(n[:, None] > 0, unit(s), x[rng.choice(len(x), k)])
    return c


def pack(cells, size, s, rng):
    """Cells to shards: k-means of the centers, each shard with a limit on its rows; the cell that loses most goes first."""
    cap = size.sum() / s * SLACK
    c = kmeans(cells, s, 10, rng)
    for _ in range(15):
        sim = cells @ c.T
        two = np.sort(sim, 1)[:, -2:]
        of, load = np.full(len(cells), -1), np.zeros(s)
        for i in np.argsort(two[:, 0] - two[:, 1]):
            for j in np.argsort(-sim[i]):
                if load[j] + size[i] <= cap:
                    of[i] = j
                    load[j] += size[i]
                    break
            else:
                j = int(np.argmin(load))
                of[i], load[j] = j, load[j] + size[i]
        c = unit(np.stack([(cells * size[:, None])[of == j].sum(0) for j in range(s)]))
    return of, load


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    d, rng, t = Dataset("cohere-1m"), np.random.default_rng(7), time.time()
    base, q, gt = d.base, unit(np.asarray(d.queries)), np.asarray(d.gt)[:, :10]
    sample = unit(np.asarray(base[np.sort(rng.choice(len(base), 60_000, replace=False))]))
    cells = kmeans(sample, CELLS, 12, rng)
    cell_of = nearest(base, cells)
    size = np.bincount(cell_of, minlength=CELLS).astype(float)
    print(f"{CELLS} cells in {time.time() - t:.0f} s; rows a cell: {int(size.min())} to {int(size.max())}", flush=True)
    order = np.argsort(-(q @ cells.T), 1)
    for s in (4, 16, 64):
        of, load = pack(cells, size, s, rng)
        shard_of = of[cell_of]
        np.savez(OUT / f"topic-{s}.npz", shard_of=shard_of.astype(np.int16), of=of, cells=cells)
        print(f"S={s}: rows a shard {int(load.min())} to {int(load.max())}")
        for m in (1, 2, 4, 8, 16, 32, 64, 128):
            asked = np.zeros((len(q), s), bool)
            np.put_along_axis(asked, of[order[:, :m]], True, 1)
            hit = np.take_along_axis(asked, shard_of[gt], 1)
            traffic = asked.sum(0) / asked.sum()
            print(f"  nearest {m:3} cells: {asked.sum(1).mean():5.2f} shards asked (p95 {int(np.percentile(asked.sum(1), 95))}), recall at most {hit.mean():.4f}; "
                  f"busiest shard {traffic.max() * s:.1f} times the mean")
    print(f"{time.time() - t:.0f} s")
