"""Quantized IVF with refine, and ScaNN, against calipers's kernel at matched recall: one process, one core.

A reviewer wrote: "You beat Faiss HNSWFlat; Milvus runs quantized IVF with refine, and you never ran
Milvus." This script runs those indexes from the Faiss and ScaNN wheels, in the same session as the
kernel, by the protocol of JOURNAL P70 (baselines.py --passes 7 and caliperslab --passes 7):

- one thread, pinned to one core (IVFBENCH_CORE; by default the last core this process may use);
- the dataset's first 200 queries, one query a call, k = 10;
- one untimed pass over all queries, then seven timed passes; each query keeps its best time;
- the median and p95 of those best times, picked from the sorted list as caliperslab picks them;
- recall@10 against the dataset's ground truth (gt.i32).

Engines (IVFBENCH_ENGINES picks some):

- kernel: caliperslab at P70's settings, tail 0.5 (pg_calipers's default) at probes 64 to 2048, and
  tail 1 at probes 128 to 2048. It is a Rust binary with no Python binding, so it runs as a child of
  this script, on the same core. It runs first, and at tail 0.5 again last, so drift shows.
- sq8: IVF{nlist},SQ8 with no refine (Milvus's IVF_SQ8).
- sq8-refine, pqfs-refine, rabitq-refine, rabitqfs-refine: IVF{nlist} with SQ8, PQ{d/2}x4fsr (4-bit
  fast scan, two dimensions a code, on residuals), RaBitQ, or RaBitQ fast scan, each wrapped in an
  IndexRefine over a flat copy of the raw vectors. k_factor is the candidates re-ranked over k.
- scann: the config in ScaNN's README for about 1M rows: 2 * sqrt(N) leaves, a 250,000-row
  training sample, score_ah(2, anisotropic_quantization_threshold=0.2), reorder with float32
  vectors, dot product. The vectors are unit length, so dot product ranks as L2 does.

Every Faiss index uses nlist = 4 * sqrt(N) (4,000 at 1M). They share one k-means (10 iterations,
Faiss's default for IVF), and the refined ones share one flat copy of the vectors.

Build times are on the one core. build_s of a Faiss index counts the shared k-means, and for a
refined index the flat copy too. rss_mb is how much this process's anonymous resident memory grew
while the index was built; for a refined index it adds the flat copy (raw_mb). For the kernel it is
its child's anonymous memory just after its build. The memory map of the dataset counts for none.

The kernel's times are taken inside caliperslab and leave out the host's exact scoring of the 15 or so
rows it returns. The Faiss and ScaNN times are taken around each Python call, so they include the
call. P70 compared the same way.

Rows go to log.tsv as experiment "ivfbench" (set VECBENCH_LOG for smoke tests). At the end it prints
a table, and for each recall target the fastest setting of each engine that reaches it.

Usage:
    .venv/bin/python -I lab/vec/ivfbench.py cohere-1m glove-1m

Knobs (environment):
    IVFBENCH_CORE           the core to pin to
    IVFBENCH_ROWS           use the first N rows; the ground truth is then computed here, exactly
    IVFBENCH_NQ             queries (200)
    IVFBENCH_PASSES         timed passes (7)
    IVFBENCH_ENGINES        comma list (kernel,sq8,sq8-refine,pqfs-refine,rabitq-refine,rabitqfs-refine,scann)
    IVFBENCH_NPROBE         Faiss nprobe list (8,16,32,64,128,256,512)
    IVFBENCH_KF             one k_factor list for every refined index (by default each has its own)
    IVFBENCH_SCANN_LEAVES   ScaNN leaves_to_search list (16,32,64,128,256)
    IVFBENCH_SCANN_REORDER  ScaNN reorder list (50,100,200,400)
    IVFBENCH_KERNEL         kernel runs at the start, "tail:probes,...;tail:probes,..." ("" skips)
    IVFBENCH_KERNEL_LAST    kernel runs at the end, same form ("" skips)
    CALIPERSLAB               kernel binary (/root/vecbench/provenlab-a5c93ca wrote P70's rows)
    IVFBENCH_TMP            where to write the cut dataset the kernel reads when IVFBENCH_ROWS is set
"""
import os, sys

CORE = int(os.environ.get("IVFBENCH_CORE", max(os.sched_getaffinity(0))))
os.sched_setaffinity(0, {CORE})  # before any library starts a thread; the kernel's child inherits it
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ[_v] = "1"

import argparse, ctypes, gc, importlib.metadata, json, math, subprocess, tempfile, time, traceback
from pathlib import Path

import faiss
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT, Dataset, log, recall


def ints(s):
    return [int(x) for x in s.split(",") if x.strip()]


K = 10
PASSES = int(os.environ.get("IVFBENCH_PASSES", "7"))
NQ = int(os.environ.get("IVFBENCH_NQ", "200"))
ROWS = int(os.environ.get("IVFBENCH_ROWS", "0"))
ALL = ["kernel", "sq8", "sq8-refine", "pqfs-refine", "rabitq-refine", "rabitqfs-refine", "scann"]
ENGINES = [e for e in os.environ.get("IVFBENCH_ENGINES", ",".join(ALL)).split(",") if e]
CALIPERSLAB = os.environ.get("CALIPERSLAB", "/root/vecbench/provenlab-a5c93ca")
P70_T05 = "0.5:64,128,256,512,1024,2048"
KERNEL = os.environ.get("IVFBENCH_KERNEL", P70_T05 + ";1:128,256,512,1024,2048")
KERNEL_LAST = os.environ.get("IVFBENCH_KERNEL_LAST", P70_T05)
NPROBE = ints(os.environ.get("IVFBENCH_NPROBE", "8,16,32,64,128,256,512"))
KF = {"sq8-refine": [2, 4], "pqfs-refine": [2, 4, 10], "rabitq-refine": [4, 10, 25], "rabitqfs-refine": [4, 10, 25]}
if os.environ.get("IVFBENCH_KF"):
    KF = {e: ints(os.environ["IVFBENCH_KF"]) for e in KF}
SCANN_LEAVES = ints(os.environ.get("IVFBENCH_SCANN_LEAVES", "16,32,64,128,256"))
SCANN_REORDER = ints(os.environ.get("IVFBENCH_SCANN_REORDER", "50,100,200,400"))
# Faiss factory code of each engine's base index ({m}: d / 2 sub-quantizers). sq8 and sq8-refine share one.
SPEC = {"sq8": "SQ8", "sq8-refine": "SQ8", "pqfs-refine": "PQ{m}x4fsr", "rabitq-refine": "RaBitQ", "rabitqfs-refine": "RaBitQfs"}
TARGETS = [0.90, 0.95, 0.97, 0.99, 0.995]
LIBC = ctypes.CDLL("libc.so.6")
RESULTS, FAILED = [], []


def anon_mb(pid="self"):
    """Anonymous resident memory of a process, in MiB."""
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith("RssAnon:"):
                return int(line.split()[1]) / 1024
    return float("nan")


def settle():
    """Free what Python and malloc hold for nothing, then read this process's anonymous memory."""
    gc.collect()
    LIBC.malloc_trim(0)
    return anon_mb()


def lib_version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "none"


class Run:
    """One dataset as the engines see it: rows, queries, ground truth, and the directory the kernel reads."""

    def __init__(self, name, tmp):
        ds = Dataset(name)
        self.name, self.d = name, ds.d
        self.n = min(ROWS, ds.n) if ROWS else ds.n
        self.nq = min(NQ, ds.nq)
        self.X = np.asarray(ds.base[: self.n])  # the memory map; Faiss copies what it adds
        self.Q = np.ascontiguousarray(ds.queries[: self.nq])
        if self.n == ds.n:
            self.gt, self.kdir = ds.gt[: self.nq], ROOT / name
            return
        # A cut: exact neighbours among the first n rows, written out as a dataset for caliperslab.
        flat = faiss.IndexFlatL2(self.d)
        flat.add(self.X)
        _, gt = flat.search(self.Q, 100)
        del flat
        self.gt = gt.astype(np.int32)
        self.kdir = Path(tmp) / f"{name}-{self.n}"
        self.kdir.mkdir(parents=True, exist_ok=True)
        self.X.tofile(self.kdir / "base.f32")
        self.Q.tofile(self.kdir / "queries.f32")
        self.gt.tofile(self.kdir / "gt.i32")
        meta = {"n": self.n, "d": self.d, "nq": self.nq, "metric": ds.meta["metric"], "gt_k": 100}
        (self.kdir / "meta.json").write_text(json.dumps(meta))


def timed(search, nq):
    """Found ids and each query's best time (ms) of PASSES timed passes, after one untimed pass over all queries."""
    ids, ms = np.full((nq, K), -1, dtype=np.int64), np.full(nq, np.inf)
    for p in range(PASSES + 1):
        for i in range(nq):
            t = time.perf_counter()
            found = search(i)
            took = (time.perf_counter() - t) * 1e3
            if p == 0:
                ids[i, : len(found)] = found[:K]
            else:
                ms[i] = min(ms[i], took)
    return ids, ms


def record(run, label, engine, setting, rec, p50, p95, build_s, rss_mb, **extra):
    RESULTS.append(dict(dataset=run.name, label=label, engine=engine, setting=setting, recall=rec, p50=p50, p95=p95,
                        build_s=build_s, rss_mb=rss_mb))
    log("ivfbench", run.name, engine=engine, setting=setting, recall=f"{rec:.4f}", ms_p50=f"{p50:.3f}",
        ms_p95=f"{p95:.3f}", build_s=f"{build_s:.1f}", rss_mb=f"{rss_mb:.0f}", rows=run.n, nq=run.nq, passes=PASSES,
        core=CORE, **extra)


def measure(run, label, engine, setting, search, build_s, rss_mb, **extra):
    ids, ms = timed(search, run.nq)
    s = np.sort(ms)
    record(run, label, engine, setting, recall(ids, run.gt), s[run.nq // 2], s[run.nq * 95 // 100], build_s, rss_mb,
           **extra)


def kernel(run, specs, when):
    """caliperslab as in P70: one build and one sweep of probes per "tail:probes" spec."""
    for spec in [s for s in specs.split(";") if s.strip()]:
        tail, probes = spec.split(":")
        cmd = [CALIPERSLAB, str(run.kdir), "--nq", str(run.nq), "--probes", probes, "--passes", str(PASSES),
               "--tail", tail, "--hedge", "0.4"]
        print("#", " ".join(cmd), flush=True)
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        build_s = rss = seg_mb = float("nan")
        lists = "?"
        for line in p.stdout:
            f = dict(w.split("=", 1) for w in line.split() if "=" in w)
            if line.startswith("built"):
                rss = anon_mb(p.pid)  # the segment is built and held; the searches have not started
                build_s, lists = float(f["build_s"]), f["lists"]
                seg_mb = float(f["bytes_per_row"]) * run.n / 2**20
                print("#", line.rstrip(), f"rss_anon_mb={rss:.0f}", flush=True)
            elif line.startswith("k="):
                label = f"kernel t{tail}" + (" (last)" if when == "last" else "")
                record(run, label, "calipers-kernel", f"tail={tail},probes={f['probes']}", float(f["recall"]),
                       float(f["ms_median"]), float(f["ms_p95"]), build_s, rss, bin=Path(CALIPERSLAB).name, lists=lists,
                       seg_mb=f"{seg_mb:.0f}", when=when)
            elif not line.startswith("rotation_"):
                print("# caliperslab:", line.rstrip(), flush=True)
        if p.wait():
            raise RuntimeError(f"caliperslab exited with {p.returncode}")


def faiss_part(run):
    """Every Faiss engine asked for: one k-means, one flat copy for the refined ones, one base index at a time."""
    groups = {}
    for e in ENGINES:
        if e in SPEC:
            groups.setdefault(SPEC[e], []).append(e)
    if not groups:
        return
    X, d, n = run.X, run.d, run.n
    nlist = int(4 * math.sqrt(n))
    nprobes = [p for p in NPROBE if p <= nlist]
    t = time.perf_counter()
    km = faiss.Kmeans(d, nlist, niter=10, max_points_per_centroid=256, seed=1234)
    km.train(X)
    cent = np.ascontiguousarray(km.centroids)
    del km
    kmeans_s = time.perf_counter() - t
    print(f"# k-means: {nlist} lists in {kmeans_s:.1f} s", flush=True)
    rng = np.random.default_rng(1)
    sample = np.ascontiguousarray(X[np.sort(rng.choice(n, size=min(n, 100_000), replace=False))])  # trains the codes

    flat, flat_s, raw_mb = None, 0.0, 0.0
    if any(e.endswith("-refine") for e in ENGINES):
        before, t = settle(), time.perf_counter()
        flat = faiss.IndexFlatL2(d)
        for i in range(0, n, 100_000):
            flat.add(X[i : i + 100_000])
        flat_s, raw_mb = time.perf_counter() - t, settle() - before
        print(f"# flat copy for refine: {flat_s:.1f} s, {raw_mb:.0f} MiB", flush=True)

    Qv = [run.Q[i : i + 1] for i in range(run.nq)]
    D, I = np.empty((1, K), dtype=np.float32), np.empty((1, K), dtype=np.int64)
    for spec, engines in groups.items():
        factory = f"IVF{nlist},{spec.format(m=d // 2)}"
        try:
            before, t = settle(), time.perf_counter()
            index = faiss.index_factory(d, factory)
            ivf = faiss.extract_index_ivf(index)
            ivf.quantizer.add(cent)  # trained, so train() below trains only the codes
            index.train(sample)
            for i in range(0, n, 100_000):
                index.add(X[i : i + 100_000])
            own_s, own_mb = time.perf_counter() - t, settle() - before
            print(f"# {factory}: built in {own_s:.1f} s after k-means, {own_mb:.0f} MiB", flush=True)
            extra = dict(factory=factory, lib=f"faiss-{faiss.__version__}")
            if hasattr(ivf, "qb"):
                extra["qb"] = ivf.qb
            for e in engines:
                if not e.endswith("-refine"):
                    for nprobe in nprobes:
                        ivf.nprobe = nprobe
                        measure(run, e, e, f"nprobe={nprobe}", lambda i: index.search(Qv[i], K, D=D, I=I)[1][0],
                                kmeans_s + own_s, own_mb, **extra)
                    continue
                r = faiss.IndexRefine(index, flat)  # re-ranks k * k_factor candidates on the raw vectors
                for nprobe in nprobes:
                    for kf in KF[e]:
                        ivf.nprobe, r.k_factor = nprobe, kf
                        measure(run, e, e, f"nprobe={nprobe},k_factor={kf}", lambda i: r.search(Qv[i], K, D=D, I=I)[1][0],
                                kmeans_s + own_s + flat_s, own_mb + raw_mb, raw_mb=f"{raw_mb:.0f}", **extra)
                del r
            del index, ivf
        except Exception:
            traceback.print_exc()
            FAILED.append(f"{run.name} {factory}")
    del flat


def scann_part(run):
    import scann

    n = run.n
    leaves = max(2, int(2 * math.sqrt(n)))
    before, t = settle(), time.perf_counter()
    b = (scann.scann_ops_pybind.builder(run.X, K, "dot_product")
         .tree(num_leaves=leaves, num_leaves_to_search=min(leaves, 100), training_sample_size=min(n, 250_000))
         .score_ah(2, anisotropic_quantization_threshold=0.2)
         .reorder(100)
         .set_n_training_threads(1))
    s = b.build()
    s.set_num_threads(1)
    build_s, rss = time.perf_counter() - t, settle() - before
    print(f"# scann: {leaves} leaves, built in {build_s:.1f} s, {rss:.0f} MiB", flush=True)
    Q = run.Q
    for L in [x for x in SCANN_LEAVES if x <= leaves]:
        for R in SCANN_REORDER:
            measure(run, "scann", "scann", f"leaves={L},reorder={R}", lambda i: s.search(Q[i], K, R, L)[0], build_s, rss,
                    num_leaves=leaves, lib=f"scann-{lib_version('scann')}")
    del s, b


def guarded(what, f, *args):
    try:
        f(*args)
    except Exception:
        traceback.print_exc()
        FAILED.append(what)


def summary():
    for name in dict.fromkeys(r["dataset"] for r in RESULTS):
        rows = [r for r in RESULTS if r["dataset"] == name]
        print(f"\n## {name}\n")
        print(f"{'engine':<22} {'setting':<26} {'recall':>7} {'p50 ms':>8} {'p95 ms':>8} {'build s':>8} {'rss MiB':>8}")
        for r in rows:
            print(f"{r['label']:<22} {r['setting']:<26} {r['recall']:>7.4f} {r['p50']:>8.3f} {r['p95']:>8.3f} "
                  f"{r['build_s']:>8.1f} {r['rss_mb']:>8.0f}")
        print(f"\nfastest median in ms (its recall) at recall >= target, {name}:\n")
        print(f"{'engine':<22}" + "".join(f"{t:>17}" for t in TARGETS))
        for lab in dict.fromkeys(r["label"] for r in rows):
            cells = []
            for target in TARGETS:
                ok = [r for r in rows if r["label"] == lab and r["recall"] >= target]
                best = min(ok, key=lambda r: r["p50"]) if ok else None
                cells.append(f"{best['p50']:.3f} ({best['recall']:.4f})" if best else "-")
            print(f"{lab:<22}" + "".join(f"{c:>17}" for c in cells))


def main():
    ap = argparse.ArgumentParser(description="Quantized IVF with refine and ScaNN against calipers's kernel, one core.")
    ap.add_argument("datasets", nargs="*", default=["cohere-1m", "glove-1m"])
    a = ap.parse_args()
    faiss.omp_set_num_threads(1)
    print(f"# core {CORE}, passes {PASSES}, nq {NQ}, rows {ROWS or 'all'}, engines {','.join(ENGINES)}")
    print(f"# faiss {faiss.__version__}, scann {lib_version('scann')}, numpy {np.__version__}, kernel {CALIPERSLAB}",
          flush=True)
    with tempfile.TemporaryDirectory(dir=os.environ.get("IVFBENCH_TMP")) as tmp:
        for name in a.datasets:
            run = Run(name, tmp)
            print(f"# {name}: {run.n} rows, {run.d} d, {run.nq} queries, kernel reads {run.kdir}", flush=True)
            if "kernel" in ENGINES:
                guarded(f"{name} kernel (first)", kernel, run, KERNEL, "first")
            guarded(f"{name} faiss", faiss_part, run)
            if "scann" in ENGINES:
                guarded(f"{name} scann", scann_part, run)
            if "kernel" in ENGINES:
                guarded(f"{name} kernel (last)", kernel, run, KERNEL_LAST, "last")
            del run
    summary()
    if FAILED:
        print("\nFAILED: " + "; ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
