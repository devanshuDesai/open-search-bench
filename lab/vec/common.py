"""Shared by every vector-lab experiment: load a prepared dataset, score recall, log a result row."""
import json, os, time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / "data" / "vec"
LOG = Path(os.environ["VECBENCH_LOG"]) if os.environ.get("VECBENCH_LOG") else REPO / "research" / "vec" / "results" / "log.tsv"  # (VECBENCH_LOG: smoke tests)


class Dataset:
    def __init__(self, name):
        p = ROOT / name
        self.name, self.meta = name, json.loads((p / "meta.json").read_text())
        n, d, nq, k = (self.meta[x] for x in ("n", "d", "nq", "gt_k"))
        self.n, self.d, self.nq = n, d, nq
        self.base = np.memmap(p / "base.f32", dtype=np.float32, mode="r", shape=(n, d))
        self.queries = np.fromfile(p / "queries.f32", dtype=np.float32).reshape(nq, d)
        self.gt = np.fromfile(p / "gt.i32", dtype=np.int32).reshape(nq, k)
        self.gt_d = np.fromfile(p / "gt.f64", dtype=np.float64).reshape(nq, k)


def recall(found, gt, k=10):
    """Mean share of the true top-k present in each query's found ids."""
    return float(np.mean([len(set(f[:k]) & set(g[:k])) / k for f, g in zip(found, gt)]))


def log(experiment, dataset, **fields):
    """One row per measurement, appended: time, experiment, dataset, then key=value pairs. With RUN_LABEL
    set (the build measured, such as a pg_calipers commit), a row with no build field gets build=RUN_LABEL."""
    if os.environ.get("RUN_LABEL") and "build" not in fields:
        fields = {**fields, "build": os.environ["RUN_LABEL"]}
    LOG.parent.mkdir(parents=True, exist_ok=True)
    row = [time.strftime("%Y-%m-%dT%H:%M:%S"), experiment, dataset] + [f"{k}={v}" for k, v in fields.items()]
    with LOG.open("a") as f:
        f.write("\t".join(row) + "\n")
    print("\t".join(row[1:]))
