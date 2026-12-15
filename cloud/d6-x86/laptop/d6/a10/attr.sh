#!/bin/sh
# D6 A10 pre-judgment, attribution: on one install (d6off = 3896a05, every switch off), each judged
# workload alone against itself with one switch SET on (gate-esd/sql's `<w>-enable_<x>` files: SET
# plus the base file, .open likewise; the two switches det-sql has no file for are made here the
# same way), ab 6, setup subtracted, as gate.sh's ab. Then every switch SET on together (`-all`).
# Under bench.lock. Usage: attr.sh > esd-logs/d6-a10attr.log 2>&1
set -e
G=/Volumes/ExternalData/gate-esd H=/Volumes/ExternalData/repos/bitbm25-esd S=$G/sql M=/Volumes/ExternalData/esd-work/d6/a10/sql
AB="python3 $H/bench/det/ab.py" L=/Volumes/ExternalData/bench.lock SIDE=d6off
log() { echo "[$(date +%H:%M:%S)] $*"; }
W="top10-or-clean top10-or-churned top10-and-clean top10-and-churned two-field-order two-field-other sparse count-or-clean count-and-churned"
for w in $W; do for p in "" plan-; do for x in .sql .open.sql; do
  (echo "SET bitbm25.enable_generic_order_pushdown = on;"; /bin/cat $S/$p$w$x) > $M/$p$w-enable_generic_order_pushdown$x
  (echo "SET bitbm25.max_parallel_workers = -1;"; /bin/cat $S/$p$w$x) > $M/$p$w-max_parallel_workers$x
  (for s in enable_read_stream enable_index_only enable_join_limit_hint enable_pending_reuse enable_generic_order_pushdown; do
     echo "SET bitbm25.$s = on;"; done; echo "SET bitbm25.max_parallel_workers = -1;"; /bin/cat $S/$p$w$x) > $M/$p$w-all$x
done; done; done
while [ -e /Volumes/ExternalData/quiet.lock ]; do sleep 30; done
until mkdir $L 2>/dev/null; do log "bench.lock held: $(cat $L/owner.txt 2>/dev/null)"; sleep 60; done
echo "es-d6: D6 A10 pre-judgment attribution (gate-esd d6off, one switch at a time), pid $$, $(date)" > $L/owner.txt
trap '/bin/rm -f $L/owner.txt; rmdir $L' EXIT; trap 'exit 143' INT TERM
single() { echo "STDIN=$1 $G/pg-$SIDE/bin/postgres --single -D $G/data-$SIDE gate"; }
dir() { case $1 in enable_generic_order_pushdown|max_parallel_workers|all) echo $M ;; *) echo $S ;; esac; }
log "attribution on $SIDE ($(/bin/cat $G/pg-$SIDE/esd.commit 2>/dev/null))"
for x in enable_read_stream enable_index_only enable_join_limit_hint enable_pending_reuse enable_generic_order_pushdown max_parallel_workers all; do
  d=$(dir $x)
  for w in $W; do for p in "" plan-; do
    r=$($AB 6 "$(single $S/$p$w.sql)" "$(single $d/$p$w-$x.sql)" "$(single $S/$p$w.open.sql)" "$(single $d/$p$w-$x.open.sql)" | tail -1)
    echo "$x $p$w: $r"
  done; done
done
log done
