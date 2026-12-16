"""Step 4's A10 runs: gate.sh judged (d6base vs d6on, d6off vs d6on) and attr.sh (d6off, one switch
SET on at a time, then all), each row one `ab.py 2` call (2 pairs, not 6: the brief), DET_JOBS=1,
DET_WARMUP=0, setup (.open) subtracted, single-user backends. The rows and files are gate.sh's and
attr.sh's. Parallel: one ab.py per slot, each slot with its own copies of the data directories
(a single-user backend locks its data directory). Restartable: a row whose output has its median
line is not run again. Refuses while bench.wave runs.
Usage: python3 runab.py [repeat <group> <file-a> <file-b> <n>]"""
import os, subprocess, sys, threading, time

G = "/home/dev/wb/gate"; S = f"{G}/sql"; M = f"{G}/attr-sql"; OUT = f"{G}/runs"
AB = "/home/dev/wb/det/bench/det/ab.py"
JUDGED = ("top10-or-clean top10-or-churned top10-and-clean top10-and-churned count-or-clean count-or-churned "
          "count-and-clean count-and-churned two-field-order two-field-other sparse").split()
W9 = ("top10-or-clean top10-or-churned top10-and-clean top10-and-churned two-field-order two-field-other "
      "sparse count-or-clean count-and-churned").split()
SWITCHES = ("enable_read_stream enable_index_only enable_join_limit_hint enable_pending_reuse "
            "enable_generic_order_pushdown max_parallel_workers all").split()
SLOTS = [
    {"d6base": f"{G}/data-d6base", "d6on": f"{G}/data-d6on"},
    {"d6off": f"{G}/data-d6off", "d6on": f"{G}/data-d6on.1"},
    {"d6off": f"{G}/data-d6off.2"},
    {"d6off": f"{G}/data-d6off.3"},
]


def jobs():
    out = []
    for group, a, b in (("base-on", "d6base", "d6on"), ("off-on", "d6off", "d6on")):
        out += [(group, w, w, a, b, S, S) for w in JUDGED]
        out += [(group, "plan-" + w, "plan-" + w, a, b, S, S) for w in JUDGED]
        out.append((group, "build", "build", a, b, S, S))
    for x in SWITCHES:
        d = M if x in ("enable_generic_order_pushdown", "max_parallel_workers", "all") else S
        for w in W9:
            for p in ("", "plan-"):
                out.append(("attr-" + x, p + w, f"{p}{w}-{x}", "d6off", "d6off", S, d))
    return out


def single(side, data, d, f):
    return f"STDIN={d}/{f} {G}/pg-{side}/bin/postgres --single -D {data} gate"


def path(job, tag=""):
    group, fa, fb = job[:3]
    return f"{OUT}/{group}/{fa}__{fb}{tag}.txt"


def done(p):
    return os.path.exists(p) and any(l.startswith("median") for l in open(p))


def run(job, slot, tag=""):
    group, fa, fb, a, b, da, db = job
    p = path(job, tag)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cmd = ["python3", AB, "2", single(a, slot[a], da, fa + ".sql"), single(b, slot[b], db, fb + ".sql"),
           single(a, slot[a], da, fa + ".open.sql"), single(b, slot[b], db, fb + ".open.sql")]
    t0 = time.time()
    with open(p + ".part", "w") as f:
        f.write(f"# {' '.join(cmd[3:])}\n"); f.flush()
        rc = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, env=dict(os.environ, DET_JOBS="1", DET_WARMUP="0")).returncode
    os.replace(p + ".part", p)
    last = [l for l in open(p) if l.strip()][-1].strip()
    line = f"{time.strftime('%H:%M:%S', time.gmtime())} {group} {fa} vs {fb}{tag}: {last} ({time.time() - t0:.0f}s, rc {rc})"
    with lock:
        print(line, flush=True)


lock = threading.Lock()


def worker(slot, queue):
    while True:
        with lock:
            job = next((j for j in queue if {j[3], j[4]} <= slot.keys()), None)
            if job is None:
                return
            queue.remove(job)
        run(job, slot)


def main():
    if subprocess.run(["pgrep", "-f", "bench.wave"], capture_output=True).returncode == 0:
        sys.exit("bench.wave is running: no instruction counts now")
    if sys.argv[1:2] == ["repeat"]:  # one more ab 2 of a row near its threshold, on slot 0 or 1's data
        group, fa, fb, n = sys.argv[2:6]
        job = next(j for j in jobs() if j[:3] == (group, fa, fb))
        slot = next(s for s in SLOTS if {job[3], job[4]} <= s.keys())
        run(job, slot, f".repeat{n}")
        return
    queue = [j for j in jobs() if not done(path(j))]
    print(f"{len(queue)} of {len(jobs())} rows to run, {len(SLOTS)} slots", flush=True)
    ts = [threading.Thread(target=worker, args=(s, queue)) for s in SLOTS]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    print("done", flush=True)


main()
