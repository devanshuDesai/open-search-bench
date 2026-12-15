#!/bin/sh
# piece-es-d: gate.sh's ab on chosen workloads only, under bench.lock.
# Usage: [DA=1] [FULL=1] c8ab.sh <reps> <pgA:dataA> <pgB:dataB> <workload>...   (sides as gate.sh's BASE/HEAD;
#        DA=1: under detalloc too, after fixseed; FULL=1: every pair's counts too)
set -e
G=/Volumes/ExternalData/gate-esd H=/Volumes/ExternalData/repos/bitbm25-esd
S=$G/sql
AB=${AB:-"python3 $H/bench/det/ab.py"}
L=/Volumes/ExternalData/bench.lock
log() { echo "[$(date +%H:%M:%S)] $*"; }
while [ -e /Volumes/ExternalData/quiet.lock ]; do sleep 30; done
while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
echo "piece-es-d gate rows (gate-esd ab.sh), pid $$, $(date)" > $L/owner.txt
trap '/bin/rm -f $L/owner.txt; rmdir $L' EXIT; trap 'exit 143' INT TERM
reps=$1 A=$2 B=$3; shift 3
pg() { echo $G/pg-${1%%:*}; }
data() { echo $G/data-${1##*:}; }
DET=$H/target/det
PRE=""; [ -n "$DA" ] && PRE="DYLD_INSERT_LIBRARIES=$DET/fixseed.dylib:$DET/detalloc.dylib"
single() { echo "$PRE STDIN=$S/$2 $(pg $1)/bin/postgres --single -D $(data $1) gate"; }
for w in "$@"; do
  r=$($AB $reps "$(single $A $w.sql)" "$(single $B $w.sql)" "$(single $A $w.open.sql)" "$(single $B $w.open.sql)")
  [ -n "$FULL" ] && echo "$r" | sed '$d'
  echo "${DA:+detalloc }$A $w vs $B $w: $(echo "$r" | tail -1)"
done
