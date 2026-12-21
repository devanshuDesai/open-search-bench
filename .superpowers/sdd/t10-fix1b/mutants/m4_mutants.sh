#!/bin/bash
# Item 2 mutants (review M4), each applied, tested, and restored from git: the pg meter tests must fail for the named reason.
. /Volumes/ExternalData/exp/osb-wp/.superpowers/sdd/t10-fix1b/w0m-env.sh
cd $W0M
mutate() { # label file python-replacement
  python3 - "$2" "$3" "$4" <<'PY'
import sys,pathlib
p=pathlib.Path(sys.argv[1]); s=p.read_text(); old,new=sys.argv[2],sys.argv[3]
assert s.count(old)==1, (sys.argv[1], old); p.write_text(s.replace(old,new))
PY
}
run() { # label
  (cd pg && cargo pgrx test pg18 --features measure scratch_server_tests) > $LOG/m4-mutant-$1.log 2>&1; echo "rc=$?" >> $LOG/m4-mutant-$1.log
}
cp src/seg.rs $LOG/../mutants/seg.rs.bak
cp pg/src/vacuum.rs $LOG/../mutants/vacuum.rs.bak
# mr: release takes the bytes back without telling the observer
mutate mr src/seg.rs "        if n > 0 {
            observe(-i64::try_from(n).unwrap_or(i64::MAX));
        }" ""
run mr; cp $LOG/../mutants/seg.rs.bak src/seg.rs
# mb: ambulkdelete never attaches
mutate mb pg/src/vacuum.rs "    unsafe {
        #[cfg(feature = \"measure\")]
        crate::scratch_server::scratch_server_attach();
        let index = PgRelation::from_pg((*info).index);
        let callback" "    unsafe {
        let index = PgRelation::from_pg((*info).index);
        let callback"
run mb; cp $LOG/../mutants/vacuum.rs.bak pg/src/vacuum.rs
git diff --stat > $LOG/m4-mutants-restored.log
