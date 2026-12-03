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
  - batched (list indexes: proven, VectorChord, PRISM): a list index knows every list it will
    read once it has ranked the list centres, so it can ask for them all at once. A query then waits one L for each step that
    missed (centres, then lists, then for the rows it rescores the table pages, the TOAST index and
    the TOAST pages, each row's reads issued together), plus misses / R. Postgres has no way to
    issue those row reads together today, and no engine here batches its lists; the batched figure
    is what a list index could do, not what any does. A graph walk (HNSW, pgvectorscale) cannot:
    each step needs the page before it.

If the first half read fewer pages than the budget holds, the rest of the budget is either left
empty ("strict", the default) or, with --sizes, given to the engine's other pages, kind by kind
(index, table, TOAST index, TOAST), the kind the first half read most often a page first
("filled": about what a cache that keeps the most-used pages would hold after a longer run).

Usage: python -I lab/vec/pagemodel.py <pg pages> <proven pages> [--dataset cohere-1m] [--cache 0.25,0.5,1,2] [--sizes FILE] [--md out.md]
"""
import argparse, collections, pathlib, sys

PAGE = 8192
LOG = pathlib.Path(__file__).resolve().parents[2] / "research" / "vec" / "results" / "log.tsv"
# Two devices: (name, read latency in microseconds, reads a second at most)
DEVICES = [("local NVMe", 80, 400_000), ("network block (EBS io2 class)", 500, 64_000)]
TARGETS = [0.95, 0.97, 0.99]
LISTS = ("proven", "vchordrq", "prism")  # list indexes: they know every list to read once the centres are ranked
NAMES = {"proven": "proven", "hnsw": "pgvector HNSW", "vchordrq": "VectorChord", "prism": "PRISM", "diskann": "pgvectorscale"}


def kind(p):
    """A page is an int: its kind letter (i index, h table, t TOAST table, x TOAST index, p proven's
    segment) in the high bits, its page number in the low 32."""
    return chr(p >> 32)


def page(k, n):
    return ord(k) << 32 | int(n)


def index_pages(pg_file, proven_file):
    """(engine, setting) -> [(file, offset)] of its lines: the page sets are read one setting at a
    time (all of them at once took more memory than the machine had)."""
    where = collections.defaultdict(list)
    for name, key in ((pg_file, lambda f: (f[0].decode(), f[1].decode())), (proven_file, lambda f: ("proven", f"probes={f[0].decode()}"))):
        with open(name, "rb") as fh:
            at = 0
            for line in fh:
                where[key(line.split(maxsplit=2))].append((name, at))
                at += len(line)
    return where


def load(lines):
    """{query: set of pages} from one setting's lines. Later lines replace earlier ones for Postgres's
    pages; proven's segment pages are added to its table and TOAST pages."""
    runs, files = {}, {}
    for name, at in lines:
        fh = files.setdefault(name, open(name, "rb"))
        fh.seek(at)
        f = fh.readline().decode().split()
        if f[0] in NAMES:  # Postgres: engine setting query pages
            qi = int(f[2])
            runs[qi] = {p for p in runs.get(qi, ()) if kind(p) == "p"} | {page(x[0], x[1:]) for x in f[3:]}
        else:  # the kernel: probes query pages
            runs.setdefault(int(f[1]), set()).update(page("p", x) for x in f[2:])
    for fh in files.values():
        fh.close()
    return runs


def read_recall(dataset):
    recall = {}
    for line in LOG.open():
        f = line.rstrip("\n").split("\t")
        if len(f) > 3 and f[1] == "pg_pages" and f[2] == dataset:
            kv = dict(x.split("=", 1) for x in f[3:])
            recall[(kv["engine"], kv["setting"])] = float(kv["recall"])
    return recall


def model(queries, cache_pages, sizes=None):
    """Train on the first half, test on the second: per test query (pages, expected misses, misses
    by step, chance an unread page of each kind is cached).

    With the engine's size in pages by kind (`sizes`, {kind: pages}), the budget the first half
    did not fill goes to the pages it did not read, kind by kind, in order of how often the first
    half read a page of that kind: close to what a cache that keeps the most-used pages would hold
    after a longer run ("filled"). Without, those pages always miss ("strict")."""
    qs = sorted(queries)
    train, test = qs[: len(qs) // 2], qs[len(qs) // 2 :]
    freq = collections.Counter(p for q in train for p in queries[q])
    cached = {p for p, _ in freq.most_common(cache_pages)}
    spare = max(0, cache_pages - len(cached))
    hit = collections.defaultdict(float)  # kind -> chance a page of it the first half did not cache is cached
    if sizes:
        unread = {k: max(0, n - sum(1 for p in cached if kind(p) == k)) for k, n in sizes.items()}
        reads = collections.Counter(kind(p) for q in train for p in queries[q] if p not in cached)
        for k in sorted(unread, key=lambda k: -reads[k] / max(1, unread[k])):
            if unread[k]:
                hit[k] = min(1.0, spare / unread[k])
                spare -= hit[k] * unread[k]
    # a list index's centres (and metapages): the index pages every query read; the rest are its lists ("l")
    centres = set.intersection(*({p for p in queries[q] if kind(p) in "ip"} for q in qs))
    out = []
    for q in test:
        miss = queries[q] - cached
        steps = collections.Counter(("c" if p in centres else "l" if kind(p) in "ip" else kind(p), kind(p)) for p in miss)
        out.append((len(queries[q]), sum(1 - hit[kind(p)] for p in miss), steps, hit))
    return out, len(cached)


def io_ms(engine, rows, device):
    """Mean I/O wait a query: synchronous, and (list indexes) batched by step."""
    _, lat, iops = device
    sync = sum(r[1] for r in rows) / len(rows) * lat / 1000
    if engine not in LISTS:
        return sync, None
    batched = 0.0
    for _, m, steps, hit in rows:
        # Dependent steps, each one request for all its pages if any of them missed: the list
        # centres, the lists, then for the rows rescored the table pages, the TOAST index's leaves
        # and the TOAST pages (13 rows a query, fetched together at each step).
        for step in "clhxt":
            cached = 1.0
            for (s, kind), n in steps.items():
                if s == step:
                    cached *= hit[kind] ** n
            batched += (1 - cached) * lat
        batched += m / iops * 1e6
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
    ap.add_argument("--sizes", help="lines `engine kind pages` (kind: i index, p proven's segment, h table, t TOAST, x TOAST index)")
    ap.add_argument("--md")
    a = ap.parse_args()
    where, recall = index_pages(a.pg, a.proven), read_recall(a.dataset)
    md = []
    say = lambda s="": (print(s), md.append(s))
    caches = [float(c) for c in a.cache.split(",")]
    order = [e for e in NAMES if any(k[0] == e for k in where)]
    keys = sorted((k for k in where if k[0] in NAMES), key=lambda k: (order.index(k[0]), recall.get(k, 0)))
    sizes = collections.defaultdict(dict)
    for line in open(a.sizes) if a.sizes else []:
        e, k, n = line.split()
        sizes[e][k] = int(n)
    results, summary, nq = {}, {}, 0  # results: (setting, cache) -> (pages, misses, cached, rows, misses by kind)
    for k in keys:
        q = load(where[k])
        nq = len(q)
        by = collections.Counter(kind(p) for s in q.values() for p in s)
        summary[k] = (sum(len(s) for s in q.values()) / nq, by, len(set().union(*q.values())))
        for c in caches:
            rows, cached = model(q, int(c * 2**30 / PAGE), sizes.get(k[0]))
            kinds = collections.Counter()
            for r in rows:
                for (_, kd), n in r[2].items():
                    kinds[kd] += n * (1 - r[3][kd])
            results[(k, c)] = (sum(r[0] for r in rows) / len(rows), sum(r[1] for r in rows) / len(rows), cached, rows,
                               {kd: v / len(rows) for kd, v in kinds.items()})
        del q
    say(f"## Pages a query reads ({a.dataset}, {nq} queries a setting)\n")
    say("| engine | setting | recall | pages a query | index | table | TOAST | distinct pages seen (MB) |")
    say("|---|---|---|---|---|---|---|---|")
    for k in keys:
        n, by, distinct = summary[k]
        say(f"| {NAMES[k[0]]} | {k[1]} | {recall.get(k, float('nan')):.4f} | {n:,.0f} | "
            f"{(by['i'] + by['p']) / nq:,.0f} | {by['h'] / nq:,.0f} | {(by['t'] + by['x']) / nq:,.0f} | {distinct * PAGE / 2**20:,.0f} |")
    fill = "the rest of the budget to the other pages, the most-read kind first" if sizes else "nothing else cached"
    say(f"\n## Misses a query, by cache size (second half of the queries; cache: the first half's most-read pages, {fill})\n")
    say("| engine | setting | recall | " + " | ".join(f"{c:g} GB" for c in caches) + " |")
    say("|---|---|---|" + "---|" * len(caches))
    for k in keys:
        say(f"| {NAMES[k[0]]} | {k[1]} | {recall.get(k, float('nan')):.4f} | " + " | ".join(f"{results[(k, c)][1]:,.0f}" for c in caches) + " |")
    say("\nWhere the misses are: index / table / TOAST (TOAST index and TOAST table), a query.\n")
    say("| engine | setting | " + " | ".join(f"{c:g} GB" for c in caches) + " |")
    say("|---|---|" + "---|" * len(caches))
    for k in keys:
        cells = []
        for c in caches:
            m = results[(k, c)][4]
            cells.append(f"{m.get('i', 0) + m.get('p', 0):,.0f} / {m.get('h', 0):,.0f} / {m.get('x', 0) + m.get('t', 0):,.0f}")
        say(f"| {NAMES[k[0]]} | {k[1]} | " + " | ".join(cells) + " |")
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
                    if e in LISTS:
                        b = at_recall([(recall[k], io_ms(e, results[(k, c)][3], dev)[1]) for k in mine], target)
                        batched.append("" if b is None else f"{b:.2f}")
                say(f"| {NAMES[e]}, synchronous | " + " | ".join(cells) + " |")
                if batched:
                    say(f"| {NAMES[e]}, all lists at once | " + " | ".join(batched) + " |")
    if a.md:
        pathlib.Path(a.md).write_text("\n".join(md) + "\n")


if __name__ == "__main__":
    sys.exit(main())
