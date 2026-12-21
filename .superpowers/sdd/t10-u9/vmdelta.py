"""Task 10 U9: the change in vm_stat's counters between two snapshots (pageins, swapins, decompressions, ...), in pages of 16 KiB.
Usage: vmdelta.py <before> <after>"""
import re
import sys


def snap(path: str) -> dict:
    out = {}
    for line in open(path):
        m = re.match(r'"?([^":]+)"?:\s+(\d+)\.', line)
        if m:
            out[m.group(1).strip()] = int(m.group(2))
    return out


a, b = snap(sys.argv[1]), snap(sys.argv[2])
keys = ["Pageins", "Pageouts", "Swapins", "Swapouts", "Decompressions", "Compressions", "Pages free"]
print(" ".join(f"{k.split()[-1] if k != 'Pages free' else 'free_end'}={(b[k] if k == 'Pages free' else b[k] - a[k])}" for k in keys))
