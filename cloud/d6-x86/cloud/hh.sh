#!/bin/bash
# Cloud copy of laptop/d6/hh.sh (D6 Step 2's attribution): head against head, one switch, prev with
# it off and head with it on, both at the head commit (one install), over the switch's own
# workloads and the failed ones' modules. Paths and plumbing only differ from the laptop's.
# Usage: hh.sh <head commit> <setting> <on value> <off value> <modules> [resume pair]
c=${1:?} s=${2:?} on=${3:?} off=${4:?} mods=${5:?} resume=${6:-}
. /home/dev/env.sh
c=$(git -C /home/dev/bitbm25 rev-parse --verify "$c^{commit}") || exit 1
Q=/Volumes/ExternalData/quiet.lock
mkdir $Q || { echo "quiet.lock already held: $(cat $Q/owner.txt 2>/dev/null)"; exit 1; }
echo "D6 head-against-head $s (bench.wave 4), pid $$, $(date)" > $Q/owner.txt
trap 'rm -rf $Q; echo "== quiet.lock removed $(date)"' EXIT
trap 'exit 143' TERM INT HUP
D=/home/dev/wb/d6 n=${s#bitbm25.}
cd /home/user/open-search-bench
echo "== start $(date -u +%FT%TZ) $s on=$on off=$off modules $mods ${resume:+resume $resume}"
uv run --offline python -m bench.wave 4 --dataset synthetic-500000 \
  --side prev=$D/pg-${c:0:7}:$D/data-hh-$n-off:$c --side head=$D/pg-${c:0:7}:$D/data-hh-$n-on:$c \
  --side-options prev=$s=$off --side-options head=$s=$on \
  --clients 1,4,8 --pairs 5 --modules $mods --report bench/reports/wave-4-hh-$n-x86.md ${resume:+--resume $resume}
echo "== wave.py exit $? $(date -u +%FT%TZ)"
