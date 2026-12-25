"""A cache model over the pages each query read: how each engine would do if its index and table
did not fit in memory. A model of page counts, not a measurement of time.

Input: the page sets lab/vec/pages.py wrote (Postgres's engines, and calipers's table and TOAST
pages), calipers's segment pages from the kernel (`caliperslab --pages`), and the recall of each
setting on the second half of the queries (research/vec/results/log.tsv, rows `pg_recall` or
`pg_pages` with `recall_test`).

The queries are split in two halves: the first warms the cache, the second is counted (--swap: the
other way round, a check on how much the result owes to the split). Four
caches of C bytes (index, table and TOAST pages in one budget), because the result depends on the
cache and none of them is Postgres's clock sweep or the kernel's page cache:

  frozen    the C/8 KiB pages the first half read most; the second half does not change it.
  uniform   frozen, and the budget the first half did not fill spread evenly over the engine's
            unread pages (needs --sizes).
  ranked    frozen, and that budget given to one kind of page at a time (index, table, TOAST index,
            TOAST), the kind with the most reads a page in the first half first (needs --sizes).
  lru       least recently used, warmed by the first half and updated by the second. The traces
            hold the pages a query read, not their order: a query's pages are taken in page order.

500 queries do not read enough distinct pages to fill a cache of 1 GiB or more for the smaller
indexes; there, frozen and lru leave the rest empty (too few hits), and uniform and ranked guess
what a longer run would have cached. Read a ranking at that size only where all four agree.

Time, two bounds for one device (read latency L, at most R reads a second; a slower device scales
both by the same factor):
  serial    every miss waits L. An upper bound: pgvector HNSW (PrefetchBuffer on Postgres 18),
            VectorChord (read streams) and PRISM (list prefetch, heap read stream) already overlap
            some reads; calipers's page faults and pgvectorscale's reads do not, as far as their code shows.
  steps     (list indexes, lru cache) one L for each dependent step with a miss: list centres,
            lists, table pages, TOAST index, TOAST pages; plus misses / R. A lower bound that no
            engine reaches today: it assumes every read of a step is issued at once.

Usage: python -I lab/vec/pagemodel.py <pg pages> <calipers pages> [--dataset cohere-1m] [--cache 0.25,0.5,1,2] [--sizes FILE] [--swap] [--md out.md]
  --sizes  lines `engine kind pages` (kinds: i index, p calipers's segment, h table, t TOAST, x TOAST index)
"""
import argparse, collections, math, pathlib, sys

PAGE = 8192
LOG = pathlib.Path(__file__).resolve().parents[2] / "research" / "vec" / "results" / "log.tsv"
DEVICE = ("local NVMe", 80, 400_000)  # name, read latency in microseconds, reads a second at most
TARGETS = [0.95, 0.97, 0.99]
LISTS = ("calipers", "vchordrq", "prism")  # list indexes: they know every list to read once the centres are ranked
NAMES = {"calipers": "calipers", "hnsw": "pgvector HNSW", "vchordrq": "VectorChord", "prism": "PRISM", "diskann": "pgvectorscale"}
POLICIES = ("frozen", "uniform", "ranked", "lru")


def kind(p):
    """A page is an int: its kind letter (i index, h table, t TOAST table, x TOAST index, p calipers's
    segment) in the high bits, its page number in the low 32."""
    return chr(p >> 32)


def page(k, n):
    return ord(k) << 32 | int(n)


def index_pages(pg_file, calipers_file):
    """(engine, setting) -> {source: {query: (file, offset)}}, the last line of each query in each
    source: a setting's page sets are read one at a time (all at once took more memory than the
    machine had), and a rerun replaces a query's line rather than adding to it."""
    where = collections.defaultdict(lambda: collections.defaultdict(dict))
    for name, src in ((pg_file, "pg"), (calipers_file, "kernel")):
        with open(name, "rb") as fh:
            at = 0
            for line in fh:
                f = line.split(maxsplit=3)
                if src == "pg":
                    key, qi = (f[0].decode(), f[1].decode()), int(f[2])
                else:
                    key, qi = ("calipers", f"probes={f[0].decode()}"), int(f[1])
                where[key][src][qi] = (name, at)
                at += len(line)
    return where


def load(key, sources):
    """{query: set of pages} for one setting. calipers's come from two sources (the kernel's segment
    pages, Postgres's table and TOAST pages), which must hold the same queries."""
    if key[0] == "calipers" and set(sources.get("pg", {})) != set(sources.get("kernel", {})):
        sys.exit(f"{key}: the kernel's and Postgres's page files hold different queries")
    runs, files = collections.defaultdict(set), {}
    for src, lines in sources.items():
        for qi, (name, at) in lines.items():
            fh = files.setdefault(name, open(name, "rb"))
            fh.seek(at)
            f = fh.readline().decode().split()
            if src == "pg":
                runs[qi] |= {page(x[0], x[1:]) for x in f[3:]}
            else:
                runs[qi] |= {page("p", x) for x in f[2:]}
    for fh in files.values():
        fh.close()
    return dict(runs)


def read_recall(dataset, swap=False):
    """(engine, setting) -> recall on the second half of the queries (the last row logged wins); with
    swap, on the first half (from the recall on all of them: the halves are the same size)."""
    recall = {}
    for line in LOG.open():
        f = line.rstrip("\n").split("\t")
        if len(f) > 3 and f[1] in ("pg_pages", "pg_recall") and f[2] == dataset:
            kv = dict(x.split("=", 1) for x in f[3:])
            if "recall_test" in kv:
                kv["engine"] = kv["engine"].replace("proven", "calipers")  # (its name in the rows logged before the rename)
                r = float(kv["recall_test"])
                recall[(kv["engine"], kv["setting"])] = 2 * float(kv["recall"]) - r if swap else r
    return recall


def all_cached(n, spare, unread):
    """Chance that n given pages, none of them in the trained cache, are all among `spare` pages
    drawn at random from `unread` (without replacement)."""
    if n > spare:
        return 0.0
    return math.exp(sum(math.log((spare - j) / (unread - j)) for j in range(n))) if n else 1.0


def halves(queries, swap=False):
    """(train, test): the first and second half of the queries in order, or with swap the reverse."""
    qs = sorted(queries)
    first, second = qs[: len(qs) // 2], qs[len(qs) // 2 :]
    return (second, first) if swap else (first, second)


def model(queries, cache_pages, policy, sizes=None, swap=False):
    """Per query of the test half: (pages, misses, {(step, kind): chance it misses at all},
    {(step, kind): misses}). For uniform and ranked the misses are expected values."""
    qs = sorted(queries)
    train, test = halves(queries, swap)
    testing = set(test)
    # a list index's centres (and metapages): the index pages every query read; the rest are its lists ("l")
    centres = set.intersection(*({p for p in queries[q] if kind(p) in "ip"} for q in qs))
    step = lambda p: "c" if p in centres else "l" if kind(p) in "ip" else kind(p)
    out = []
    if policy == "lru":
        cache = collections.OrderedDict()
        for q in train + test:
            miss = collections.Counter()
            for p in sorted(queries[q]):
                if p in cache:
                    cache.move_to_end(p)
                else:
                    miss[(step(p), kind(p))] += 1
                    cache[p] = None
                    if len(cache) > cache_pages:
                        cache.popitem(last=False)
            if q in testing:
                out.append((len(queries[q]), sum(miss.values()), {k: 1.0 for k in miss}, dict(miss)))
        return out
    freq = collections.Counter(p for q in train for p in queries[q])
    cached = {p for p, _ in freq.most_common(cache_pages)}
    spare = max(0, cache_pages - len(cached))
    unread = {k: max(0, n - sum(1 for p in cached if kind(p) == k)) for k, n in (sizes or {}).items()}
    share = {}  # kind -> pages of the spare budget given to it
    if policy == "uniform" and unread:
        total = sum(unread.values())
        share = {k: spare * u / total for k, u in unread.items()} if total else {}
    elif policy == "ranked" and unread:
        reads = collections.Counter(kind(p) for q in train for p in queries[q])
        for k in sorted(unread, key=lambda k: -reads[k] / max(1, sizes[k])):
            share[k] = min(spare, unread[k])
            spare -= share[k]
    for q in test:
        miss = collections.Counter((step(p), kind(p)) for p in queries[q] - cached)
        hit = {k: share.get(k, 0) / unread[k] if unread.get(k) else 0.0 for k in {kd for _, kd in miss}}
        expected = sum(n * (1 - hit[kd]) for (_, kd), n in miss.items())
        steps = {}
        for (s, kd), n in miss.items():
            steps[(s, kd)] = 1 - all_cached(n, int(share.get(kd, 0)), unread[kd]) if unread.get(kd) else 1.0
        out.append((len(queries[q]), expected, steps, {sk: n * (1 - hit[sk[1]]) for sk, n in miss.items()}))
    return out


def at_recall(points, target):
    """y at the target recall, linear between the two settings around it; None outside them. Of
    settings with the same recall, the cheaper one."""
    best = {}
    for r, y in points:
        best[r] = min(y, best.get(r, y))
    pts = sorted(best.items())
    for r, y in pts:
        if r == target:
            return y
    for (r0, y0), (r1, y1) in zip(pts, pts[1:]):
        if r0 < target < r1:
            return y0 + (y1 - y0) * (target - r0) / (r1 - r0)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pg"), ap.add_argument("calipers")
    ap.add_argument("--dataset", default="cohere-1m")
    ap.add_argument("--cache", default="0.25,0.5,1,2", help="GiB")
    ap.add_argument("--sizes")
    ap.add_argument("--swap", action="store_true", help="train on the second half, count the first")
    ap.add_argument("--md")
    a = ap.parse_args()
    where, recall = index_pages(a.pg, a.calipers), read_recall(a.dataset, a.swap)
    half = "first" if a.swap else "second"
    sizes = collections.defaultdict(dict)
    for line in open(a.sizes) if a.sizes else []:
        e, k, n = line.split()
        sizes[e][k] = int(n)
    policies = POLICIES if a.sizes else ("frozen", "lru")
    caches = [float(c) for c in a.cache.split(",")]
    keys = [k for k in where if k[0] in NAMES]
    missing = [k for k in keys if k not in recall]
    if missing:
        sys.exit(f"no held-out recall logged for {missing}: run pages.py --recall-only")
    order = [e for e in NAMES if any(k[0] == e for k in keys)]
    keys.sort(key=lambda k: (order.index(k[0]), recall[k]))
    md = []
    say = lambda s="": (print(s, flush=True), md.append(s))
    res, summary = {}, {}  # res[(key, cache, policy)] = (misses, rows, misses by kind)
    for k in keys:
        q = load(k, where[k])
        n = len(q)
        by = collections.Counter(kind(p) for s in q.values() for p in s)
        summary[k] = (n, sum(len(s) for s in q.values()) / n, by, len(set().union(*q.values())))
        for c in caches:
            budget = int(c * 2**30 / PAGE)
            for pol in policies:
                rows = model(q, budget, pol, sizes.get(k[0]), a.swap)
                kinds = collections.Counter()
                for r in rows:
                    for (_, kd), m in r[3].items():
                        kinds[kd] += m
                res[(k, c, pol)] = (sum(r[1] for r in rows) / len(rows), rows, {kd: v / len(rows) for kd, v in kinds.items()})
            # how full the frozen cache is from the training half alone
            res[(k, c, "fill")] = min(1.0, len({p for qi in halves(q, a.swap)[0] for p in q[qi]}) / budget)
        del q
    say(f"## Pages a query reads ({a.dataset}; recall on the {half} half of the queries, which the cache model counts)\n")
    say("| engine | setting | queries | recall | pages a query | index | table | TOAST | distinct pages read (MiB) |")
    say("|---|---|---|---|---|---|---|---|---|")
    for k in keys:
        n, avg, by, distinct = summary[k]
        say(f"| {NAMES[k[0]]} | {k[1]} | {n} | {recall[k]:.4f} | {avg:,.0f} | {(by['i'] + by['p']) / n:,.0f} | {by['h'] / n:,.0f} | "
            f"{(by['t'] + by['x']) / n:,.0f} | {distinct * PAGE / 2**20:,.0f} |")
    say("\nHow full the frozen cache is from the training half alone (below 100%, frozen and lru leave the rest empty):\n")
    say("| engine | setting | " + " | ".join(f"{c:g} GiB" for c in caches) + " |")
    say("|---|---|" + "---|" * len(caches))
    for k in keys:
        say(f"| {NAMES[k[0]]} | {k[1]} | " + " | ".join(f"{res[(k, c, 'fill')]:.0%}" for c in caches) + " |")
    say("\n## Misses a query, by setting (" + ", ".join(policies) + ")\n")
    say("| engine | setting | recall | " + " | ".join(f"{c:g} GiB" for c in caches) + " |")
    say("|---|---|---|" + "---|" * len(caches))
    for k in keys:
        say(f"| {NAMES[k[0]]} | {k[1]} | {recall[k]:.4f} | " + " | ".join(" / ".join(f"{res[(k, c, p)][0]:,.0f}" for p in policies) for c in caches) + " |")
    if a.sizes:
        say("\nWhere the misses are (ranked cache): index / table / TOAST (TOAST index and TOAST table), a query.\n")
        say("| engine | setting | " + " | ".join(f"{c:g} GiB" for c in caches) + " |")
        say("|---|---|" + "---|" * len(caches))
        for k in keys:
            cells = []
            for c in caches:
                m = res[(k, c, "ranked")][2]
                cells.append(f"{m.get('i', 0) + m.get('p', 0):,.0f} / {m.get('h', 0):,.0f} / {m.get('x', 0) + m.get('t', 0):,.0f}")
            say(f"| {NAMES[k[0]]} | {k[1]} | " + " | ".join(cells) + " |")
    name, lat, iops = DEVICE
    for target in TARGETS:
        say(f"\n## At recall {target} (interpolated between settings)\n")
        say("Misses a query, " + " / ".join(policies) + ":\n")
        say("| engine | pages a query | " + " | ".join(f"{c:g} GiB" for c in caches) + " |")
        say("|---|---|" + "---|" * len(caches))
        for e in order:
            mine = [k for k in keys if k[0] == e]
            pages = at_recall([(recall[k], summary[k][1]) for k in mine], target)
            if pages is None:
                say(f"| {NAMES[e]} | out of range ({min(recall[k] for k in mine):.3f} to {max(recall[k] for k in mine):.3f}) |" + " |" * len(caches))
                continue
            cells = [" / ".join(f"{at_recall([(recall[k], res[(k, c, p)][0]) for k in mine], target):,.0f}" for p in policies) for c in caches]
            say(f"| {NAMES[e]} | {pages:,.0f} | " + " | ".join(cells) + " |")
        say(f"\nI/O wait a query, ms, {name} ({lat} µs a read, {iops:,} reads/s), lru cache: serial (upper bound) / steps (list indexes, lower bound):\n")
        say("| engine | " + " | ".join(f"{c:g} GiB" for c in caches) + " |")
        say("|---|" + "---|" * len(caches))
        for e in order:
            mine = [k for k in keys if k[0] == e]
            cells = []
            for c in caches:
                serial = at_recall([(recall[k], res[(k, c, "lru")][0] * lat / 1000) for k in mine], target)
                if serial is None:
                    cells.append("")
                    continue
                cell = f"{serial:.2f}"
                if e in LISTS:
                    def steps(rows):
                        return sum(len({s for s, _ in r[2]}) * lat + r[1] / iops * 1e6 for r in rows) / len(rows) / 1000  # µs to ms
                    cell += f" / {at_recall([(recall[k], steps(res[(k, c, 'lru')][1])) for k in mine], target):.2f}"
                cells.append(cell)
            say(f"| {NAMES[e]} | " + " | ".join(cells) + " |")
    if a.md:
        pathlib.Path(a.md).write_text("\n".join(md) + "\n")


if __name__ == "__main__":
    sys.exit(main())
