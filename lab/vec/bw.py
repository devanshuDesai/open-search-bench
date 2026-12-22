"""Memory bandwidth of contend.py's streamer: 1, 2, 3 and 4 copies at once, 8 s each. Each copy of 512 MB reads 512 MB
and writes 512 MB; reported as GB/s of reads plus writes, per process and in total."""
import multiprocessing as mp, time
import numpy as np

def streamer(seconds, out):
    a = np.ones(64 << 20); b = np.empty_like(a)
    np.copyto(b, a)
    n, t0 = 0, time.time()
    while time.time() - t0 < seconds:
        np.copyto(b, a); np.copyto(a, b); n += 2
    out.put(n * 2 * a.nbytes / (time.time() - t0) / 1e9)

if __name__ == "__main__":
    ctx = mp.get_context("spawn")
    for k in (1, 2, 3, 4):
        q = ctx.Queue()
        ps = [ctx.Process(target=streamer, args=(8, q)) for _ in range(k)]
        for p in ps: p.start()
        r = [q.get() for _ in ps]
        for p in ps: p.join()
        print(f"streamers={k} per_process_GBps={','.join(f'{x:.1f}' for x in r)} total_GBps={sum(r):.1f}", flush=True)
