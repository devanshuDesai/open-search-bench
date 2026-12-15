#!/bin/zsh
# D6 Step 2's attribution: es-d6 copy of gate-esd/d6/hh.sh plus PAUSE_F1BOT (as run.sh). Head against
# head, one switch, prev with it off and head with it on, both at the head commit (one install),
# over the switch's own workloads and the failed ones' modules.
# Usage: [PAUSE_F1BOT=1] hh.sh <head commit> <setting> <on value> <off value> <modules>
#   e.g. hh.sh 3896a05 bitbm25.enable_read_stream on off bench.scale
#        hh.sh 3896a05 bitbm25.max_parallel_workers -1 0 bench.scale
c=${1:?} s=${2:?} on=${3:?} off=${4:?} mods=${5:?}
c=$(git -C /Volumes/ExternalData/repos/bitbm25-esd rev-parse --verify "$c^{commit}") || exit 1
Q=/Volumes/ExternalData/quiet.lock
/bin/mkdir $Q || { echo "quiet.lock already held: $(cat $Q/owner.txt 2>/dev/null)"; exit 1; }
echo "es-d6: D6 head-against-head $s (bench.wave 4), pid $$, $(date)" > $Q/owner.txt
F1=()
resume() { [ ${#F1} -gt 0 ] && kill -CONT $F1 2>/dev/null && echo "== resumed f1bot (${F1})"; /bin/rm -rf $Q; echo "== quiet.lock removed $(date)"; }
trap 'exit 143' TERM INT HUP
trap resume EXIT
for i in {1..180}; do [ -d /Volumes/ExternalData/bench.lock ] || break; sleep 10; done
[ -d /Volumes/ExternalData/bench.lock ] && { echo "bench.lock still held after 30 min"; exit 1; }
if [ -n "$PAUSE_F1BOT" ]; then
  F1=($(pgrep -f 'f1bot corpus'))
  [ ${#F1} -gt 0 ] && kill -STOP $F1 && echo "== paused f1bot (${F1}) $(date)"
fi
D=/Volumes/ExternalData/gate-esd/d6 n=${s#bitbm25.}
cd /Volumes/ExternalData/repos/open-search-bench-es
UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -m bench.wave 4 --dataset synthetic-500000 \
  --side prev=$D/pg-${c:0:7}:$D/data-hh-$n-off:$c --side head=$D/pg-${c:0:7}:$D/data-hh-$n-on:$c \
  --side-options prev=$s=$off --side-options head=$s=$on \
  --clients 1,4,8 --pairs 5 --modules $mods --report bench/reports/wave-4-hh-$n.md
echo "== wave.py exit $? $(date)"
