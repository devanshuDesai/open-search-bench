#!/bin/bash
# The calipers kernel's unsafe code under AddressSanitizer and Miri (round 15, objection 7: "a search kernel with 80 unsafe
# blocks inside a database server").
#   ASan  the whole test suite (nightly, -Zsanitizer=address), release code built for this CPU as the kernel's own
#         .cargo/config.toml builds it (target-cpu=native: AVX-512 here), with debug assertions and overflow checks;
#         --no-fail-fast, so a report in one test binary does not skip the others
#   Miri  the unit tests of the unsafe kernels and of reading damaged files, one at a time, four ways: x86_64 baseline
#         (the scalar paths), x86_64 with AVX2/FMA/F16C/SSE4.2 on (those kernels), aarch64 (the NEON code that needs no
#         dot-product instructions) and aarch64 with +dotprod (the int8 kernels, which are compiled only with it).
#         Each run must report "1 passed": a filter that matches no test fails the run.
# Installs the nightly toolchain, removes it, Miri's sysroots and the build directories at the end (the disk holds
# about 8 GB). Each cargo step runs through work.sh (never beside a timed benchmark).
# Run as: bash lab/vec/sanitize.sh [KERNEL_DIR]   (default /root/vecbench/proven-push)
# SANITIZE_SKIP_ASAN=1 runs only Miri. SANITIZE_OWN_NIGHTLY=1 uninstalls nightly at the end even if it was installed
# before this run (a run that was stopped and started again). MIRI_TIMEOUT limits each Miri run (default 1800 s); the
# limit starts when work.sh lets the run start, not while it waits behind other work.
K=${1:-/root/vecbench/proven-push}
L=${SANITIZE_LOG:-/root/vecbench/sanitize.log}
T=/root/vecbench/target-san
W=/root/vecbench/work.sh
say() { echo "$(date +%H:%M:%S) $*" | tee -a $L; }
free_gb() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
[ -e $L ] && mv -- $L $L.$(date +%s)  # (the counts at the end read this run's lines only)
[ "$(free_gb)" -ge 5 ] || { say "only $(free_gb) GB free: stop"; exit 1; }
OWN_NIGHTLY=0
rustup toolchain list | grep -q '^nightly' || OWN_NIGHTLY=1
[ "${SANITIZE_OWN_NIGHTLY:-0}" = 1 ] && OWN_NIGHTLY=1
cleanup() {
  rm -rf -- $T "$HOME/.cache/miri"
  [ $OWN_NIGHTLY = 1 ] && rustup toolchain uninstall nightly >> $L 2>&1
  say "$T and Miri's sysroots removed$([ $OWN_NIGHTLY = 1 ] && echo ", nightly uninstalled") ($(free_gb) GB free)"
}
trap cleanup EXIT
rustup toolchain install nightly --profile minimal --component miri,rust-src >> $L 2>&1 || { say "nightly install failed"; exit 1; }
cd $K || exit 1
say "kernel $(git rev-parse --short HEAD), $(rustc +nightly --version)"
if [ "${SANITIZE_SKIP_ASAN:-0}" != 1 ]; then
say "asan"
( export CARGO_TARGET_DIR=$T/asan RUSTFLAGS="-Zsanitizer=address -C target-cpu=native" RUSTDOCFLAGS="-Zsanitizer=address" \
    CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_DEBUG=line-tables-only CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 \
    CARGO_PROFILE_RELEASE_DEBUG_ASSERTIONS=true CARGO_PROFILE_RELEASE_OVERFLOW_CHECKS=true \
    ASAN_OPTIONS=detect_leaks=0:abort_on_error=1:halt_on_error=1
  $W cargo +nightly test --release --target x86_64-unknown-linux-gnu --tests --no-fail-fast 2>&1 ) > $L.asan 2>&1
say "asan rc=$? :: $(grep -E '^test result' $L.asan | awk '{p+=$4; f+=$6; i+=$8} END {print p" passed, "f" failed, "i" ignored"}') in $(grep -c '^test result' $L.asan) binaries, $(grep -c 'ERROR: AddressSanitizer' $L.asan) ASan reports"
grep -B2 -A30 "ERROR: AddressSanitizer" $L.asan | head -60 >> $L
rm -rf -- $T/asan
fi
LIB="scan::tests::the_sketch_kernel_matches_the_plain_one scan::tests::the_level_kernels_match_the_plain_loops
 scan::tests::the_row_kernels_match_the_plain_ones scan::tests::the_rotation_kernel_matches_the_plain_one
 scan::tests::the_half_rotation_kernels_match_the_plain_one scan::tests::codes_of_four_bits_pack_and_unpack
 scan::tests::push_set_finds_every_set_row_in_range scan::tests::the_next_set_bit_is_found_across_words
 scan::tests::halves_round_to_nearest_even check::tests::sums_are_the_same_on_every_path_at_any_width
 check::tests::crc32c_is_the_standard_one_on_every_path check::tests::a_fold_into_an_unaligned_buffer_is_an_error"
INT="review_four:tiny_segments_and_last_rows review_four:a_truncated_segment_is_refused_without_a_panic
 review_four:a_corrupt_header_is_refused_without_a_panic review_four:nibbles_of_minus_eight_are_read_without_a_panic
 exact:refuses_what_is_not_a_segment"
miri() {  # name target rustflags cargo-args...
  local name=$1 target=$2 flags=$3; shift 3
  # (-Zmiri-ignore-leaks: rayon's pool threads, which build() starts, never exit; Miri would end the run on them)
  RUSTFLAGS="$flags" CARGO_TARGET_DIR=$T/miri MIRIFLAGS="-Zmiri-env-forward=RAYON_NUM_THREADS -Zmiri-ignore-leaks" RAYON_NUM_THREADS=1 \
    $W timeout ${MIRI_TIMEOUT:-1800} cargo +nightly miri test --target $target "$@" -- --exact --test-threads=1 > $L.miri 2>&1
  local rc=$?
  local res=$(grep -E '^test result' $L.miri | tail -1)
  local verdict=ok
  if [ $rc -ne 0 ]; then verdict="FAIL(rc=$rc)"; elif ! grep -q " 1 passed" <<< "$res"; then verdict="FAIL(no test ran)"; fi
  say "miri $name $* $verdict :: ${res:-no result} $(grep -E 'Undefined Behavior|unsupported operation' $L.miri | head -1)"
  [ $verdict != ok ] && grep -E -A12 "Undefined Behavior|unsupported operation|panicked|error:" $L.miri | head -30 >> $L
}
for cfg in "x86:x86_64-unknown-linux-gnu:" "avx2:x86_64-unknown-linux-gnu:-C target-feature=+avx2,+fma,+f16c,+sse4.2,+popcnt" \
           "neon:aarch64-unknown-linux-gnu:" "dotprod:aarch64-unknown-linux-gnu:-C target-feature=+dotprod"; do
  IFS=: read name target flags <<< "$cfg"
  for t in $LIB; do miri $name $target "$flags" --lib $t; done
  for it in $INT; do miri $name $target "$flags" --test ${it%%:*} ${it#*:}; done
done
say "sanitize done: $(grep -c ' miri .* ok ::' $L) Miri runs ok, $(grep -c ' miri .* FAIL' $L) failed"
