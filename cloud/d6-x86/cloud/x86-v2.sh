#!/bin/sh
# Step 5: bench_v2 at fd58fc6 (A) and 3896a05 (B), one whole run a side through v2ab.py, both at
# once (DET_JOBS=2), as docs/x86-count.md's bench_v2 step. Run from the cloud-pilot worktree.
X=/home/dev/wb/x86 G=/home/dev/wb/x86/data/gate
cd /home/dev/wb/det
echo "[$(date -u +%T)] start"
DET_JOBS=2 python3 bench/det/v2ab.py 1 "$X/bins/fd58fc6/bench_v2 $G/corpus.txt 100000 $G/q-v2.tsv" \
  "$X/bins/3896a05/bench_v2 $G/corpus.txt 100000 $G/q-v2.tsv" --out $X/runs/v2
echo "[$(date -u +%T)] v2ab exit $?"
