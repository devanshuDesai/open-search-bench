#!/bin/bash
# Item 2 GREEN (review M4): W0m's pg meter tests, its measure tests, and each feature set compiling.
. /Volumes/ExternalData/exp/osb-wp/.superpowers/sdd/t10-fix1b/w0m-env.sh
cd $W0M/pg
cargo pgrx test pg18 --features measure scratch_server_tests > $LOG/m4-pg-green.log 2>&1; echo "pg=$?" >> $LOG/m4-pg-green.log
cargo pgrx test pg18 --features measure measure_tests > $LOG/m4-pg-measure.log 2>&1; echo "measure_tests=$?" >> $LOG/m4-pg-measure.log
for f in "" "measure" "pg_test" "measure injection_points" "pg_test injection_points"; do
  echo "== features: [$f]" >> $LOG/m4-check.log
  cargo check --features "$f" --tests >> $LOG/m4-check.log 2>&1; echo "check[$f]=$?" >> $LOG/m4-check.log
done
cd $W0M && cargo test --features measure > $LOG/m4-engine-all.log 2>&1; echo "engine_all=$?" >> $LOG/m4-engine-all.log
