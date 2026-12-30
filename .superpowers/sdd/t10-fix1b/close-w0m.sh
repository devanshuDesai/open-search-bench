#!/bin/bash
# Close (item 2 at its commit 82563f7): the same checks as m4-green.sh, rerun on the committed tree.
. /Volumes/ExternalData/exp/osb-wp/.superpowers/sdd/t10-fix1b/w0m-env.sh
cd $W0M && git rev-parse --short HEAD > $LOG/close-w0m-head.log && git status --short >> $LOG/close-w0m-head.log
cd $W0M/pg
cargo pgrx test pg18 --features measure scratch_server_tests > $LOG/close-w0m-pg-scratch.log 2>&1; echo "pg=$?" >> $LOG/close-w0m-pg-scratch.log
cargo pgrx test pg18 --features measure measure_tests > $LOG/close-w0m-pg-measure.log 2>&1; echo "measure_tests=$?" >> $LOG/close-w0m-pg-measure.log
for f in "" "measure" "pg_test" "measure injection_points" "pg_test injection_points"; do
  echo "== features: [$f]" >> $LOG/close-w0m-check.log
  cargo check --features "$f" --tests >> $LOG/close-w0m-check.log 2>&1; echo "check[$f]=$?" >> $LOG/close-w0m-check.log
done
cd $W0M && cargo test --features measure > $LOG/close-w0m-engine-all.log 2>&1; echo "engine_all=$?" >> $LOG/close-w0m-engine-all.log
