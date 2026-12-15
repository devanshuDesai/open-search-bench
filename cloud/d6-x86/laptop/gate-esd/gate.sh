#!/bin/sh
# piece-es-d D4 Step 3: Part D's extension instruction gate (A10's method; gate-esb2/gate6.sh):
# release 18.7 copies, extensions installed by rustup's 0ef1bc386 (setup.sh install); data
# directories from `bench.scale det-setup` (setup.sh data) with max_parallel_* 0; single-user
# backends under bitbm25's bench/det/ab.py, under bench.lock. Sides: BASE (pg-base:data-base, wave4
# c2fa63d) and HEAD (pg-head:data-head, Part D's head); override as BASE=<pg>:<data>.
# Usage:
#   gate.sh sql        det-sql into gate-esd/sql, then `check` on both data directories (no lock)
#   gate.sh judged     base vs head: the judged queries (ab 6, <= 1.005), their planning (ab 6,
#                      <= 1.005), REINDEX (ab 6, <= 1.03)
#   gate.sh reported   head alone (ab 3): bench.scale's PART_C_PAIRS (partition_by tenant 1% and
#                      10% vs unclustered, top 10 and count; a 10% range of the partition_by
#                      timestamp vs the unclustered one; 16 partitions pruned vs not, each
#                      statistics mode; global vs partition)
set -e
G=/Volumes/ExternalData/gate-esd H=/Volumes/ExternalData/repos/bitbm25-esd OSB=/Volumes/ExternalData/repos/open-search-bench-es
S=$G/sql PORT=29597
BASE=${BASE:-base:base} HEAD=${HEAD:-head:head}
AB="python3 $H/bench/det/ab.py"
L=/Volumes/ExternalData/bench.lock
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python"
JUDGED="top10-or-clean top10-or-churned top10-and-clean top10-and-churned count-or-clean count-or-churned count-and-clean count-and-churned two-field-order two-field-other sparse"
log() { echo "[$(date +%H:%M:%S)] $*"; }
waitquiet() {
  while [ -e /Volumes/ExternalData/quiet.lock ]; do sleep 30; done
  while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
}
lock() {
  until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
  echo "piece-es-d D4 gate $1 (gate-esd, $BASE vs $HEAD), pid $$, $(date)" > $L/owner.txt
  trap '/bin/rm -f $L/owner.txt; rmdir $L' EXIT; trap 'exit 143' INT TERM
}
pg() { echo $G/pg-${1%%:*}; }
data() { echo $G/data-${1##*:}; }
single() { echo "STDIN=$S/$2 $(pg $1)/bin/postgres --single -D $(data $1) gate"; }
ab() { # reps file-a file-b side-a side-b: medians, setup (the .open files) subtracted
  waitquiet
  r=$($AB $1 "$(single $4 $2.sql)" "$(single $5 $3.sql)" "$(single $4 $2.open.sql)" "$(single $5 $3.open.sql)" | tail -1)
  echo "$4 $2 vs $5 $3: $r"
}
check() { # side judged|all
  B=$(pg $1)/bin D=$(data $1)
  $B/pg_ctl -D $D -l $G/server-check.log -w start > /dev/null
  set +e
  (cd $OSB && PATH=$B:$PATH $UV -m bench.scale check "postgresql://localhost:$PORT/gate" $S $2)
  rc=$?
  set -e
  $B/pg_ctl -D $D -m fast -w stop > /dev/null
  return $rc
}
case $1 in
  sql)
    /bin/rm -rf $S
    (cd $OSB && $UV -m bench.scale det-sql $S)
    git -C $OSB rev-parse HEAD > $S/osb.commit
    log "check $HEAD"; check $HEAD all
    log "check $BASE"; check $BASE judged ;;
  judged)
    lock judged
    for w in $JUDGED; do ab 6 $w $w $BASE $HEAD; done
    for w in $JUDGED; do ab 6 plan-$w plan-$w $BASE $HEAD; done
    ab 6 build build $BASE $HEAD ;;
  reported)
    lock reported
    (cd $OSB && $UV -c "from bench.scale import PART_C_PAIRS as P; print('\n'.join(f'{a} {b}' for a, b in P))") > $G/pairs.txt
    while read a b; do ab 3 $a $b $HEAD $HEAD < /dev/null; done < $G/pairs.txt ;;
  *) echo "usage: gate.sh sql|judged|reported"; exit 2 ;;
esac
log done
