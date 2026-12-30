"""Task 10 U9: self samples by function inside the subtrees of a frame (sample call trees), e.g. where a flush's time goes.
Usage: sample_self.py FILE FRAME [N]"""
import collections
import sys

import sample_tops as s


def self_under(t, frame):
    out, total, root = collections.Counter(), 0, None
    for i, (d, n, fn, lib) in enumerate(t):
        if root is not None and d <= root:
            root = None
        if root is None and frame in fn:
            root, total = d, total + n
        if root is not None:
            kids, j = 0, i + 1
            while j < len(t) and t[j][0] > d:
                if t[j][0] == min(x[0] for x in t[i + 1:j + 1]):
                    pass
                j += 1
            # direct children: the next deeper level right below d
            sub = [x for x in t[i + 1:j]]
            lvl = min((x[0] for x in sub), default=None)
            kids = sum(x[1] for x in sub if x[0] == lvl)
            out[(fn[:70], lib)] += n - kids
    return total, out


if __name__ == "__main__":
    total, out = self_under(s.tree(sys.argv[1]), sys.argv[2])
    print("total", total)
    for (fn, lib), n in out.most_common(int(sys.argv[3]) if len(sys.argv) > 3 else 20):
        print(f"{n:7d}  {fn}  ({lib})")
