#!/bin/sh
# attr.sh's file step, paths only differ: for the nine workloads (and plan-), files with
# generic_order_pushdown on, max_parallel_workers -1, and every switch on (all), each SET line
# followed by gate/sql's file (.sql and .open.sql).
set -e
S=/home/dev/wb/gate/sql M=/home/dev/wb/gate/attr-sql
mkdir -p $M
W="top10-or-clean top10-or-churned top10-and-clean top10-and-churned two-field-order two-field-other sparse count-or-clean count-and-churned"
for w in $W; do for p in "" plan-; do for x in .sql .open.sql; do
  (echo "SET bitbm25.enable_generic_order_pushdown = on;"; /bin/cat $S/$p$w$x) > $M/$p$w-enable_generic_order_pushdown$x
  (echo "SET bitbm25.max_parallel_workers = -1;"; /bin/cat $S/$p$w$x) > $M/$p$w-max_parallel_workers$x
  (for s in enable_read_stream enable_index_only enable_join_limit_hint enable_pending_reuse enable_generic_order_pushdown; do
     echo "SET bitbm25.$s = on;"; done; echo "SET bitbm25.max_parallel_workers = -1;"; /bin/cat $S/$p$w$x) > $M/$p$w-all$x
done; done; done
ls $M | wc -l
