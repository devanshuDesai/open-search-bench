#!/bin/sh
# bitbm25 write-path plan, Task 5: the instruction gates (copied from gate-esd/gate.sh), under
# bench.lock. Sides are <pg>:<data> under gate-wp: BASE (pg-base:data-base, W0) and HEAD
# (pg-head:data-head); override as BASE=<pg>:<data>. REPS pairs (n1 = 5; R28's n2 = 10).
# Usage:
#   gate.sh sql                det-sql into gate-wp/sql, then `check` on both data directories (no lock)
#   gate.sh judged [--smoke]   A10: the judged queries and their planning, BASE vs HEAD (bench/det/ab.py)
#   gate.sh build create|reindex [--smoke] [--tuple a,r,m,t]
#                              CREATE INDEX / REINDEX over data-build-<side> (setup.sh data-build),
#                              BASE on 29710 vs HEAD on 29711 (bench/det/backend_ab.py), one row each
# --smoke: one pair (judged: the first workload and its planning).
set -e
G=/Volumes/ExternalData/exp/gate-wp H=/Volumes/ExternalData/exp/bitbm25-wp OSB=/Volumes/ExternalData/exp/osb-wp
S=$G/sql PORT=29707
BASE=${BASE:-base:base} HEAD=${HEAD:-head:head}
REPS=${REPS:-5}
AB="python3 $H/bench/det/ab.py" BAB="python3 $H/bench/det/backend_ab.py"
L=/Volumes/ExternalData/bench.lock
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python"
JUDGED="top10-or-clean top10-or-churned top10-and-clean top10-and-churned count-or-clean count-or-churned count-and-clean count-and-churned two-field-order two-field-other sparse"
log() { echo "[$(date +%H:%M:%S)] $*"; }
usage() { echo "usage: gate.sh sql | judged [--smoke] | build create|reindex [--smoke] [--tuple a,r,m,t]"; exit 2; }
SMOKE= TUPLE=
cmd=$1; [ -n "$cmd" ] || usage; shift
sub=
while [ $# -gt 0 ]; do
  case $1 in
    --smoke) SMOKE=1 ;;
    --tuple) TUPLE=$2; shift ;;
    create|reindex) sub=$1 ;;
    *) usage ;;
  esac
  shift
done
[ -n "$SMOKE" ] && REPS=1
waitquiet() {
  while [ -e /Volumes/ExternalData/quiet.lock ]; do sleep 30; done
  while [ $(/bin/df -k / | awk 'NR==2{print $4}') -lt 8388608 ]; do log "waiting: under 8 GB free on /"; sleep 60; done
}
lock() {
  until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
  echo "bitbm25 write-path gate $1 (gate-wp, $BASE vs $HEAD), pid $$, $(date)" > $L/owner.txt
  trap '/bin/rm -f $L/owner.txt; rmdir $L' EXIT; trap 'exit 143' INT TERM
}
det() { [ -x $H/target/det/measure ] || sh $H/bench/det/build.sh; }
pg() { echo $G/pg-${1%%:*}; }
data() { echo $G/data-${1##*:}; }
single() { echo "STDIN=$S/$2 $(pg $1)/bin/postgres --single -D $(data $1) gate"; }
ab() { # reps file-a file-b side-a side-b: each pair and the medians, setup (the .open files) subtracted
  waitquiet
  r=$($AB $1 "$(single $4 $2.sql)" "$(single $5 $3.sql)" "$(single $4 $2.open.sql)" "$(single $5 $3.open.sql)")
  echo "$r" | sed '$d'
  echo "$4 $2 vs $5 $3: $(echo "$r" | tail -1)"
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
with_options() { # the tuple's index options on side $1, mapped per side: W0 (base) has neither
  # switch, so it runs Tuple(off, r, off, t), the threshold only (as writepath.py's neighbours do)
  [ -n "$TUPLE" ] || return 0
  (cd $OSB && $UV -c "
from bench import tuples, writes
t = writes.parse_tuple('$TUPLE')
if '${1%%:*}'.startswith('base'):
    t = tuples.Tuple(False, t.reuse, False, t.threshold_mb)
opts = [f'max_mutable_segment_size = {tuples.threshold_bytes(t)}']
if not '${1%%:*}'.startswith('base'):
    opts += [f'pending_analyzed = {str(t.analyzed).lower()}', f'merge_on_insert = {str(t.merge).lower()}']
print(', ' + ', '.join(opts))")
}
build_files() { # side: the build workloads for that side, in $G/build-<side>/ (each self-contained:
  # create builds the index and drops it; reindex rebuilds the one prepare.sql made). The base's
  # reuse is the tuple's unless BASE_REUSE=on|off names the other W0 baseline (a candidate's build
  # rows compare against both, R17)
  d=$G/build-${1%%:*}; mkdir -p $d
  o="tokenizer = 'whitespace'$(with_options $1)"
  reuse=$(echo "$TUPLE" | cut -s -d, -f2); [ -n "$reuse" ] || reuse=off
  case ${1%%:*} in base*) reuse=${BASE_REUSE:-$reuse} ;; esac
  printf '%s\n' "SET bitbm25.enable_pending_reuse = $reuse;" "CREATE INDEX docs_idx ON docs USING bitbm25 (body) WITH ($o);" "DROP INDEX docs_idx;" > $d/create.sql
  printf '%s\n' "SET bitbm25.enable_pending_reuse = $reuse;" "REINDEX INDEX docs_idx;" > $d/reindex.sql
  printf '%s\n' "SET bitbm25.enable_pending_reuse = $reuse;" "SELECT 1;" > $d/open.sql
  printf '%s\n' "DROP INDEX IF EXISTS docs_idx;" > $d/prepare-create.sql
  printf '%s\n' "DROP INDEX IF EXISTS docs_idx;" "CREATE INDEX docs_idx ON docs USING bitbm25 (body) WITH ($o);" > $d/prepare-reindex.sql
}
case $cmd in
  sql)
    /bin/rm -rf $S
    (cd $OSB && $UV -m bench.scale det-sql $S)
    git -C $OSB rev-parse HEAD > $S/osb.commit
    log "check $HEAD"; check $HEAD all
    log "check $BASE"; check $BASE judged ;;
  judged)
    set -- $JUDGED; [ -n "$SMOKE" ] && set -- $1
    lock judged
    det
    for w in "$@"; do ab $REPS $w $w $BASE $HEAD; done
    for w in "$@"; do ab $REPS plan-$w plan-$w $BASE $HEAD; done ;;
  build)
    [ -n "$sub" ] || usage
    A=${BASE%%:*}:build-${BASE##*:} B=${HEAD%%:*}:build-${HEAD##*:}
    build_files $A; build_files $B
    lock "build $sub"
    det
    waitquiet
    for s in $A $B; do # the index reindex rebuilds, made once (single-user, before the postmasters start)
      $(pg $s)/bin/postgres --single -D $(data $s) gate < $G/build-${s%%:*}/prepare-$sub.sql > /dev/null
    done
    PGDATABASE=gate $BAB $REPS "A $(pg $A) $(data $A) 29710" "B $(pg $B) $(data $B) 29711" \
      --work-a $G/build-${A%%:*}/$sub.sql --open-a $G/build-${A%%:*}/open.sql \
      --work-b $G/build-${B%%:*}/$sub.sql --open-b $G/build-${B%%:*}/open.sql ;;
  *) usage ;;
esac
log done
