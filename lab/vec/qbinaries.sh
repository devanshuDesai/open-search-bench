#!/bin/bash
# Is our own build of Qdrant (all our runs before 2026-12-24) as fast as the binary of its Docker image? And what does the
# development mode cost? One collection, loaded once; each round starts each of the four servers in turn on the same files.
#   usage: qbinaries.sh [PART]     (a part of paired.py: t100, t1000, ...; ROUNDS: 6; nothing else running)
cd "$(dirname "$0")/../.." || exit 1
PY=".venv/bin/python -I -B" PART=${1:-t100} ROUNDS=${ROUNDS:-6}
L=${QBIN_LOG:-/root/vecbench/qbinaries.log}
NOPX="env -u https_proxy -u HTTPS_PROXY -u http_proxy -u HTTP_PROXY"
IMAGE=/root/vecbench/qdrant-image/run-qdrant OWN=/root/vecbench/qdrant-v1.20.3/qdrant
export QDRANT_CONF=/root/vecbench/qdrant-image/qdrant QDRANT_STORAGE=/dev/shm/qdrant-storage
say() { echo "$(date +%H:%M:%S) $*" | tee -a "$L"; }
pgrep -f "[q]drant --disable-telemetry" >/dev/null && { say "a server runs: stop"; exit 1; }
[ -e "$QDRANT_STORAGE" ] && { say "$QDRANT_STORAGE exists: stop"; exit 1; }
cleanup() {
  $NOPX QDRANT_BIN=$IMAGE sh lab/vec/qdrant.sh stop >> "$L" 2>&1
  if [ -d /dev/shm/qdrant-storage ]; then rm -rf -- /dev/shm/qdrant-storage; fi
  rm -f -- /dev/shm/qdrant-storage.segments
  if [ -d /root/vecbench/qdrant-image/qdrant/storage/audit ]; then rm -rf -- /root/vecbench/qdrant-image/qdrant/storage/audit; fi
  say "cleaned up"
}
trap cleanup EXIT
case $PART in served) C=cohere_1m_int8_m32 A="--fields m100 --m 32 --ef-construct 256" ;; *) C=cohere_1m_int8_$PART A="--fields m${PART#t} --tenant" ;; esac
server() { $NOPX QDRANT_BIN=$1 QDRANT_MODE=$2 ${3:-} sh lab/vec/qdrant.sh start >> "$L" 2>&1 9>&- || { say "qdrant did not start"; exit 1; }; }
halt() { $NOPX QDRANT_BIN=$IMAGE sh lab/vec/qdrant.sh stop >> "$L" 2>&1; }
server $IMAGE production
$NOPX $PY lab/vec/qdrantbench.py load cohere-1m --collection $C --quant int8 --segments 2 $A --bulk >> "$L" 2>&1 || { say "load failed"; exit 1; }
$NOPX $PY lab/vec/qdrantbench.py settle cohere-1m --collection $C >> "$L" 2>&1 || { say "settle failed"; exit 1; }
halt; say "$C loaded"
V=("image production" "own production" "own development" "image development")
for ((r = 0; r < ROUNDS; r++)); do
  for ((i = 0; i < 4; i++)); do
    k=$(((i + r) % 4)); [ $((r % 2)) = 1 ] && k=$((3 - k))
    set -- ${V[$k]}; b=$IMAGE; [ "$1" = own ] && b=$OWN
    server $b $2 "taskset -c 0-2"
    $NOPX $PY lab/vec/qdrantbench.py same cohere-1m --collection $C >> "$L" 2>&1 || { say "the restart changed the segments"; exit 1; }
    $NOPX $PY lab/vec/paired.py qdrant $PART "$1-$2" $r "$(cut -d' ' -f1 $QDRANT_STORAGE.pid)" >> "$L" 2>&1 || { say "$1 $2 failed"; exit 1; }
    halt
  done
  say "round $r"
done
say "qbinaries done"
