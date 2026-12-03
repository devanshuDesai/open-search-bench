"""A cache model over the pages each query read: how each engine would do if its index and table
did not fit in memory.

Input: the page sets lab/vec/pages.py wrote (Postgres's engines, and proven's table and TOAST
pages), proven's index pages from the kernel (`provenlab --pages`), and the recall pages.py logged
for each setting (research/vec/results/log.tsv, rows `pg_pages`).

The model: a cache of C bytes holds the 8 KiB pages the first half of the queries used most (index,
table and TOAST pages in the same budget). Each query of the second half then misses the pages it
reads that are not in the cache. Reported per engine and setting, then at equal recall
(interpolated between an engine's settings), for each C.

Latency, two ways, for a device with read latency L and a ceiling of R reads a second:
  - synchronous: every engine today reads a page when it needs it (Postgres's ReadBuffer; proven's
    page faults on its mapped file), so each miss costs L.
  - batched (proven only): proven knows every list it will read once it has ranked the list
    centres, so it can ask for them all at once. A query then waits one L for each step that
    missed (centres, then lists, then for the rows it rescores the table pages, the TOAST index and
    the TOAST pages, each row's reads issued together), plus misses / R. Postgres has no way to
    issue those row reads together today; the batched figure is what proven could do, not what it does.

If the first half read fewer pages than the budget holds, the rest of the budget is either left
empty ("strict", the default) or, with --sizes, spread evenly over the engine's other pages
("filled": what a cache warmed by a longer run would hold, if its other pages were equally likely).

Usage: python -I lab/vec/pagemodel.py <pg pages> <proven pages> [--dataset cohere-1m] [--cache 0.25,0.5,1,2] [--sizes FILE] [--md out.md]
"""
import argparse, collections, pathlib, sys

PAGE = 8192
LOG = pathlib.Path(__file__).resolve().parents[2] / "research" / "vec" / "results" / "log.tsv"
# Two devices: (name, read latency in microseconds, reads a second at most)
DEVICES = [("local NVMe", 80, 400_000), ("network block (EBS io2 class)", 500, 64_000)]
TARGETS = [0.95, 0.97, 0.99]
NAMES = {"proven": "proven", "hnsw": "pgvector HNSW", "vchordrq": "VectorChord", "prism": "PRISM", "diskann": "pgvectorscale"}


def read_pages(pg_file, proven_file):
    """(engine, setting) -> {query: set of page names}; a name is a kind letter and a page number:
    i index, h table, t TOAST table, x TOAST index, p proven's segment. Later lines replace earlier ones."""
    runs = collections.defaultdict(dict)
    for line in open(pg_file):
        e, label, qi, *pages = line.split()
        runs[(e, label)][int(qi)] = set(pages)
    for line in open(proven_file):
        probes, qi, *pages = line.split()
        runs[("proven", f"probes={probes}")].setdefault(int(qi), set()).update("p" + p for p in pages)
    return runs


def read_recall(dataset):
    recall = {}
    for line in LOG.open():
        f = line.rstrip("\n").split("\t")
        if len(f) > 3 and f[1] == "pg_pages" and f[2] == dataset:
            kv = dict(x.split("=", 1) for x in f[3:])
            recall[(kv["engine"], kv["setting"])] = float(kv["recall"])
    return recall


def model(queries, cache_pages, total_pages=0):
    """Train on the first half, test on the second: per test query (pages, expected misses, misses
    by kind, chance an unseen page is cached). With the engine's size in pages (`total_pages`), the
    budget the first half did not fill is spread evenly over the pages it did not read ("filled");
    without, those pages always miss ("strict")."""
    qs = sorted(queries)
    train, test = qs[: len(qs) // 2], qs[len(qs) // 2 :]
    freq = collections.Counter(p for q in train for p in queries[q])
    cached = {p for p, _ in freq.most_common(cache_pages)}
    spare = max(0, cache_pages - len(cached))
    hit = min(1.0, spare / (total_pages - len(cached))) if total_pages > len(cached) else 0.0
    # proven's list centres: the segment pages every query read
    centres = set.intersection(*({p for p in queries[q] if p[0] == "p"} for q in qs))
    out = []
    for q in test:
        miss = queries[q] - cached
        kinds = collections.Counter("c" if p in centres else p[0] for p in miss)
        out.append((len(queries[q]), len(miss) * (1 - hit), kinds, hit))
    return out, len(cached)


def io_ms(engine, rows, device):
    """Mean I/O wait a query: synchronous, and (proven) batched by step."""
    _, lat, iops = device
    sync = sum(r[1] for r in rows) / len(rows) * lat / 1000
    if engine != "proven":
        return sync, None
    batched = 0.0
    for _, m, kinds, hit in rows:
        # Dependent steps, each one request for all its pages if any of them missed: the list
        # centres, the lists, then for the rows rescored the table pages, the TOAST index's leaves
        # and the TOAST pages (13 rows a query, fetched together at each step).
        steps = sum(1 - hit ** kinds[k] for k in "cphxt")
        batched += steps * lat + m / iops * 1e6
    return sync, batched / len(rows) / 1000


def at_recall(points, target):
    """Linear interpolation of y over recall between an engine's two settings around the target."""
    points = sorted(points)
    for (r0, y0), (r1, y1) in zip(points, points[1:]):
        if r0 <= target <= r1:
            return y0 if r1 == r0 else y0 + (y1 - y0) * (target - r0) / (r1 - r0)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pg"), ap.add_argument("proven")
    ap.add_argument("--dataset", default="cohere-1m")
    ap.add_argument("--cache", default="0.25,0.5,1,2")
    ap.add_argument("--sizes", help="lines `engine pages`: the engine's index, table and TOAST pages together")
    ap.add_argument("--md")
    a = ap.parse_args()
    runs, recall = read_pages(a.pg, a.proven), read_recall(a.dataset)
    md = []
    say = lambda s="": (print(s), md.append(s))
    caches = [float(c) for c in a.cache.split(",")]
    order = [e for e in NAMES if any(k[0] == e for k in runs)]
    say(f"## Pages a query reads ({a.dataset}, {len(next(iter(runs.values())))} queries a setting)\n")
    say("| engine | setting | recall | pages a query | index | table | TOAST | distinct pages seen (MB) |")
    say("|---|---|---|---|---|---|---|---|")
    keys = sorted((k for k in runs if k[0] in NAMES), key=lambda k: (order.index(k[0]), recall.get(k, 0)))
    for k in keys:
        q = runs[k]
        n = len(q)
        by = collections.Counter(p[0] for s in q.values() for p in s)
        distinct = len(set().union(*q.values()))
        say(f"| {NAMES[k[0]]} | {k[1]} | {recall.get(k, float('nan')):.4f} | {sum(len(s) for s in q.values()) / n:,.0f} | "
            f"{(by['i'] + by['p']) / n:,.0f} | {by['h'] / n:,.0f} | {(by['t'] + by['x']) / n:,.0f} | {distinct * PAGE / 2**20:,.0f} |")
    results = {}  # (engine, setting, cache) -> (pages, misses, cached, rows)
    sizes = {l.split()[0]: int(l.split()[1]) for l in open(a.sizes)} if a.sizes else {}
    for c in caches:
        for k in keys:
            rows, cached = model(runs[k], int(c * 2**30 / PAGE), sizes.get(k[0], 0))
            results[(k, c)] = (sum(r[0] for r in rows) / len(rows), sum(r[1] for r in rows) / len(rows), cached, rows)
    fill = "the rest of the budget spread evenly over the other pages" if sizes else "nothing else cached"
    say(f"\n## Misses a query, by cache size (second half of the queries; cache: the first half's most-read pages, {fill})\n")
    say("| engine | setting | recall | " + " | ".join(f"{c:g} GB" for c in caches) + " |")
    say("|---|---|---|" + "---|" * len(caches))
    for k in keys:
        say(f"| {NAMES[k[0]]} | {k[1]} | {recall.get(k, float('nan')):.4f} | " + " | ".join(f"{results[(k, c)][1]:,.0f}" for c in caches) + " |")
    say("\nHow full the cache is: pages the first half read, as a share of the budget (below 100%, the model's cache is not full).\n")
    say("| engine | setting | " + " | ".join(f"{c:g} GB" for c in caches) + " |")
    say("|---|---|" + "---|" * len(caches))
    for k in keys:
        say(f"| {NAMES[k[0]]} | {k[1]} | " + " | ".join(f"{results[(k, c)][2] / (c * 2**30 / PAGE):.0%}" for c in caches) + " |")
    for target in TARGETS:
        say(f"\n## At recall {target} (interpolated between settings)\n")
        head = "| engine | pages a query | " + " | ".join(f"misses, {c:g} GB" for c in caches) + " |"
        say(head)
        say("|---|---|" + "---|" * len(caches))
        for e in order:
            mine = [k for k in keys if k[0] == e and k in recall]
            pages = at_recall([(recall[k], results[(k, caches[0])][0]) for k in mine], target)
            if pages is None:
                say(f"| {NAMES[e]} | out of range ({min(recall[k] for k in mine):.3f} to {max(recall[k] for k in mine):.3f}) |" + " |" * len(caches))
                continue
            miss = [at_recall([(recall[k], results[(k, c)][1]) for k in mine], target) for c in caches]
            say(f"| {NAMES[e]} | {pages:,.0f} | " + " | ".join(f"{m:,.0f}" for m in miss) + " |")
        for dev in DEVICES:
            say(f"\nI/O wait a query, ms, {dev[0]} ({dev[1]} µs a read, {dev[2]:,} reads/s):\n")
            say("| engine | " + " | ".join(f"{c:g} GB" for c in caches) + " |")
            say("|---|" + "---|" * len(caches))
            for e in order:
                mine = [k for k in keys if k[0] == e and k in recall]
                cells, batched = [], []
                for c in caches:
                    s = at_recall([(recall[k], io_ms(e, results[(k, c)][3], dev)[0]) for k in mine], target)
                    cells.append("" if s is None else f"{s:.2f}")
                    if e == "proven":
                        b = at_recall([(recall[k], io_ms(e, results[(k, c)][3], dev)[1]) for k in mine], target)
                        batched.append("" if b is None else f"{b:.2f}")
                say(f"| {NAMES[e]}, synchronous | " + " | ".join(cells) + " |")
                if batched:
                    say(f"| {NAMES[e]}, all lists at once | " + " | ".join(batched) + " |")
    if a.md:
        pathlib.Path(a.md).write_text("\n".join(md) + "\n")


if __name__ == "__main__":
    sys.exit(main())
