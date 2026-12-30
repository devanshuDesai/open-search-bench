"""Task 10 U9: read macOS `sample` call trees (fs_sample.sh) and print, per file, the top-of-stack counts and, for chosen
frames, the counts of the call paths beneath which they sit (the caller chain names joined), so a flush's blocking calls
(write, rename, open, semop, a fault in memset) can be told apart. Usage: sample_tops.py FILE [FRAME ...]"""
import re
import sys
from collections import Counter

LINE = re.compile(r"^(?P<ind>[ +!:|]*)(?P<n>\d+) (?P<fn>\S.*?)  \(in (?P<lib>[^)]+)\)")


def tree(path):
    """(depth, count, function, library) per call-graph line of the first thread."""
    out, on = [], False
    for ln in open(path, errors="replace"):
        if ln.startswith("Call graph:"):
            on = True
            continue
        if on and (ln.startswith("Total number in stack") or ln.startswith("Sort by top of stack")):
            break
        m = LINE.match(ln.rstrip("\n")[4:]) if on else None
        if m:
            out.append((len(m["ind"]), int(m["n"]), m["fn"].strip(), m["lib"]))
    return out


def tops(path):
    on, c = False, []
    for ln in open(path, errors="replace"):
        if ln.startswith("Sort by top of stack"):
            on = True
            continue
        if on:
            m = re.match(r"\s+(.*?)\s+\(in ([^)]+)\)\s+(\d+)", ln)
            if m:
                c.append((int(m[3]), m[1], m[2]))
            elif ln.strip() == "" and c:
                break
    return c


def under(t, frames):
    """For each line whose function contains one of `frames`, the self-path (callers) and its count."""
    stack, got = [], Counter()
    for depth, n, fn, lib in t:
        while stack and stack[-1][0] >= depth:
            stack.pop()
        stack.append((depth, fn))
        if any(f in fn for f in frames):
            path = " < ".join(s[1].split("(")[0][:40] for s in reversed(stack[-7:-1]))
            got[(fn[:40], path)] += n
    return got


if __name__ == "__main__":
    p, frames = sys.argv[1], sys.argv[2:]
    for n, fn, lib in tops(p)[:25]:
        print(f"{n:7d}  {fn}  ({lib})")
    if frames:
        print("--")
        for (fn, path), n in under(tree(p), frames).most_common(40):
            print(f"{n:7d}  {fn}  <  {path}")
