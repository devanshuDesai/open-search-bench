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
#   gate.sh g4 [--smoke] [--analyzer a,b,...]
#                              G4 (Task 6): instructions per single-row INSERT per shipped analyzer,
#                              pending_analyzed off (data-g4-off, 29710) vs on (data-g4-on, 29711), both
#                              on pg-$G4_PG (default head; setup.sh data-g4 makes the data), through
#                              backend_ab.py with each side's own files (gate-wp/g4/g4_<analyzer>_off.sql,
#                              _on.sql, each its side a literal) and the reversed check first
# --smoke: one pair (judged: the first workload and its planning; g4: 200 INSERTs, 2 analyzers).
# BITBM25=<worktree> takes backend_ab.py and target/det from another bitbm25 worktree.
set -e
G=/Volumes/ExternalData/exp/gate-wp H=${BITBM25:-/Volumes/ExternalData/exp/bitbm25-wp} OSB=/Volumes/ExternalData/exp/osb-wp
S=$G/sql PORT=29707
BASE=${BASE:-base:base} HEAD=${HEAD:-head:head}
REPS=${REPS:-5}
AB="python3 $H/bench/det/ab.py" BAB="python3 $H/bench/det/backend_ab.py"
L=/Volumes/ExternalData/bench.lock
UV="env UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python"
JUDGED="top10-or-clean top10-or-churned top10-and-clean top10-and-churned count-or-clean count-or-churned count-and-clean count-and-churned two-field-order two-field-other sparse"
log() { echo "[$(date +%H:%M:%S)] $*"; }
usage() { echo "usage: gate.sh sql | judged [--smoke] | build create|reindex [--smoke] [--tuple a,r,m,t] | g4 [--smoke] [--analyzer a,b,...]"; exit 2; }
SMOKE= TUPLE= ANALYZERS=all
cmd=$1; [ -n "$cmd" ] || usage; shift
sub=
while [ $# -gt 0 ]; do
  case $1 in
    --smoke) SMOKE=1 ;;
    --tuple) TUPLE=$2; shift ;;
    --analyzer) ANALYZERS=$2; shift ;;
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
lock() { # what: the run, as owner.txt names it
  until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
  echo "bitbm25 write-path gate $1, pid $$, $(date)" > $L/owner.txt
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
g4_files() { # dir analyzers statements warmup: per analyzer, the off and on sides' work and open
  # files (I19): the side is a literal in each, asserted against wp.analyzed (ALTER DATABASE gate SET)
  # and the index's reloptions; each wrong state raises `bab assertion: ...` (backend_ab.py)
  mkdir -p $1
  (cd $OSB && $UV - "$@" <<'PY'
import sys
from bench import analyzers, writepath_rows

out, names, statements, warmup = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
chosen = analyzers.SHIPPED if names == "all" else [analyzers.BY_NAME[n] for n in names.split(",")]


def lit(s):
    return "'" + s.replace("'", "''") + "'"


def check(cond, msg, *args):
    return f"IF {cond} THEN RAISE EXCEPTION 'bab assertion: {msg}'{''.join(', ' + a for a in args)}; END IF;"


def tail(rows):
    return ("DO $g4$ DECLARE f bigint := bitbm25.backend_flushes(); c bigint := (SELECT count(*) FROM t); "
            "p bigint := (bitbm25.index_info('t_idx')->'pending'->>'rows')::bigint; BEGIN "
            + check(f"f <> 0 OR c <> {rows} OR p IS DISTINCT FROM {rows}", f"flushes %, rows %, pending rows %, not 0, {rows}, {rows}", "f", "c", "p")
            + " END $g4$;")


for an in chosen:
    texts = writepath_rows.rows(an.corpus, warmup + statements, seed=0)
    for side in ("off", "on"):
        opt = f"pending_analyzed={side}"
        head = [
            "DROP TABLE IF EXISTS t;",
            "CREATE TABLE t (id bigint PRIMARY KEY, body text);",
            f"CREATE INDEX t_idx ON t USING bitbm25 (body) WITH ({an.sql_options}, max_mutable_segment_size = 67108864, pending_analyzed = {side});",
            "DO $g4$ DECLARE s text := current_setting('wp.analyzed', true); o text[] := (SELECT reloptions FROM pg_class WHERE oid = 't_idx'::regclass); BEGIN "
            + check(f"s IS DISTINCT FROM '{side}'", f"wp.analyzed is %, this file is {side}", "s")
            + check(f"NOT coalesce('{opt}' = ANY (o), false)", f"t_idx has reloptions %, not {opt}", "o")
            + " END $g4$;",
        ]
        warm = [f"DO $g4$ DECLARE n bigint; BEGIN INSERT INTO t (id, body) VALUES ({10_000_001 + k}, {lit(texts[k])}); GET DIAGNOSTICS n = ROW_COUNT; "
                + check("n <> 1", f"warm-up insert {k}: % rows", "n") + " END $g4$;" for k in range(warmup)]
        timed = [f"INSERT INTO t (id, body) VALUES ({k + 1}, {lit(texts[warmup + k])});" for k in range(statements)]
        for name, lines in ((f"g4_{an.name}_{side}.sql", head + warm + timed + [tail(warmup + statements)]), (f"g4_{an.name}_{side}.open.sql", head + warm + [tail(warmup)])):
            with open(f"{out}/{name}", "w") as f:
                f.write("\n".join(lines) + "\n")
    print(an.name)
PY
  )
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
    lock "judged (gate-wp, $BASE vs $HEAD)"
    det
    for w in "$@"; do ab $REPS $w $w $BASE $HEAD; done
    for w in "$@"; do ab $REPS plan-$w plan-$w $BASE $HEAD; done ;;
  build)
    [ -n "$sub" ] || usage
    A=${BASE%%:*}:build-${BASE##*:} B=${HEAD%%:*}:build-${HEAD##*:}
    build_files $A; build_files $B
    lock "build $sub (gate-wp, $BASE vs $HEAD)"
    det
    waitquiet
    for s in $A $B; do # the index reindex rebuilds, made once (single-user, before the postmasters start)
      $(pg $s)/bin/postgres --single -D $(data $s) gate < $G/build-${s%%:*}/prepare-$sub.sql > /dev/null
    done
    PGDATABASE=gate $BAB $REPS "A $(pg $A) $(data $A) 29710" "B $(pg $B) $(data $B) 29711" \
      --work-a $G/build-${A%%:*}/$sub.sql --open-a $G/build-${A%%:*}/open.sql \
      --work-b $G/build-${B%%:*}/$sub.sql --open-b $G/build-${B%%:*}/open.sql ;;
  g4)
    P=$G/pg-${G4_PG:-head} D=$G/g4 n=2000
    [ -x $P/bin/postgres ] || { echo "no install at $P"; exit 2; }
    for s in off on; do [ -d $G/data-g4-$s ] || { echo "no $G/data-g4-$s: setup.sh data-g4"; exit 2; }; done
    [ -n "$SMOKE" ] && { n=200; [ "$ANALYZERS" = all ] && ANALYZERS=standard,whitespace; }
    built="pg-${G4_PG:-head} wp.commit $(cat $P/wp.commit 2>/dev/null || echo none), wp.sha256 $(cat $P/wp.sha256 2>/dev/null || echo none)"
    lock "g4 (gate-wp, pending_analyzed off vs on, $built)"
    log "g4: $built"
    /bin/rm -rf $D
    # the generator prints each analyzer once its four files are written; any failure stops it
    # with a non-zero status, which stops this run (set -e)
    names=$(g4_files $D $ANALYZERS $n 200)
    set -- $names
    [ $# -gt 0 ] || { echo "g4: no workload files written"; exit 2; }
    for a in "$@"; do
      for f in off off.open on on.open; do [ -s $D/g4_${a}_$f.sql ] || { echo "g4: $D/g4_${a}_$f.sql is missing"; exit 2; }; done
    done
    [ "$ANALYZERS" = all ] || [ $# -eq $(echo $ANALYZERS | tr ',' ' ' | wc -w) ] || { echo "g4: $# workloads for --analyzer $ANALYZERS"; exit 2; }
    git -C $OSB rev-parse HEAD > $D/osb.commit
    [ -x $H/target/det/measure ] || sh $H/bench/det/build.sh
    for a in "$@"; do
      waitquiet
      log "g4 $a: off (A, data-g4-off) vs on (B, data-g4-on), $n INSERTs, pg-${G4_PG:-head}"
      r=$(PGDATABASE=gate $BAB $REPS "A $P $G/data-g4-off 29710" "B $P $G/data-g4-on 29711" --reversed-check \
        --work-a $D/g4_${a}_off.sql --open-a $D/g4_${a}_off.open.sql --work-b $D/g4_${a}_on.sql --open-b $D/g4_${a}_on.open.sql)
      echo "$r"
      echo "$r" | tail -1 | tr -d , | awk -v a=$a -v n=$n '$1 == "median" { printf "g4 %s: off %.0f, on %.0f instructions per INSERT, on/off %s\n", a, $3 / n, $5 / n, $7 }'
    done ;;
  *) usage ;;
esac
log done
