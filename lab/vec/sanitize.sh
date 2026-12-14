#!/bin/bash
# The proven kernel's unsafe code under AddressSanitizer and Miri (round 15, objection 7: "a search kernel with 80 unsafe
# blocks inside a database server").
#   ASan  the whole test suite (nightly, -Zsanitizer=address), release code with debug assertions and overflow checks
#   Miri  the unit tests of the unsafe kernels and of reading damaged files, one at a time, three ways: x86_64 baseline
#         (the scalar paths), x86_64 with AVX2/FMA/F16C/SSE4.2 on (those kernels), and aarch64 (NEON, interpreted)
# Installs the nightly toolchain, removes it and the build directories at the end (the disk holds about 8 GB).
# Run as: bash lab/vec/sanitize.sh [KERNEL_DIR]   (default /root/vecbench/proven-push; no timed benchmark running)
K=${1:-/root/vecbench/proven-push}
L=${SANITIZE_LOG:-/root/vecbench/sanitize.log}
T=/root/vecbench/target-san
say() { echo "$(date +%H:%M:%S) $*" | tee -a $L; }
free_gb() { df --output=avail -BG / | tail -1 | tr -dc 0-9; }
[ "$(free_gb)" -ge 5 ] || { say "only $(free_gb) GB free: stop"; exit 1; }
cleanup() { rm -rf -- $T; rustup toolchain uninstall nightly >> $L 2>&1; say "nightly and $T removed ($(free_gb) GB free)"; }
trap cleanup EXIT
rustup toolchain install nightly --profile minimal --component miri,rust-src >> $L 2>&1 || { say "nightly install failed"; exit 1; }
cd $K || exit 1
say "kernel $(git rev-parse --short HEAD), $(rustc +nightly --version)"
say "asan"
( export CARGO_TARGET_DIR=$T/asan RUSTFLAGS="-Zsanitizer=address" RUSTDOCFLAGS="-Zsanitizer=address" \
    CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_DEBUG=line-tables-only CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 \
    CARGO_PROFILE_RELEASE_DEBUG_ASSERTIONS=true CARGO_PROFILE_RELEASE_OVERFLOW_CHECKS=true \
    ASAN_OPTIONS=detect_leaks=0:abort_on_error=1:halt_on_error=1
  cargo +nightly test --release --target x86_64-unknown-linux-gnu --tests 2>&1 ) > $L.asan 2>&1
say "asan rc=$? :: $(grep -E '^test result' $L.asan | awk '{p+=$4; f+=$6; i+=$8} END {print p" passed, "f" failed, "i" ignored"}') $(grep -c 'ERROR: AddressSanitizer' $L.asan) ASan reports"
grep -B2 -A30 "ERROR: AddressSanitizer" $L.asan | head -60 >> $L
rm -rf -- $T/asan
LIB="the_sketch_kernel_matches_the_plain_one the_level_kernels_match_the_plain_loops the_row_kernels_match_the_plain_ones
 the_rotation_kernel_matches_the_plain_one the_half_rotation_kernels_match_the_plain_one codes_of_four_bits_pack_and_unpack
 push_set_finds_every_set_row_in_range the_next_set_bit_is_found_across_words halves_round_to_nearest_even
 sums_are_the_same_on_every_path_at_any_width crc32c_is_the_standard_one_on_every_path a_fold_into_an_unaligned_buffer_is_an_error"
INT="review_four:tiny_segments_and_last_rows review_four:a_truncated_segment_is_refused_without_a_panic
 review_four:a_corrupt_header_is_refused_without_a_panic review_four:nibbles_of_minus_eight_are_read_without_a_panic
 exact:refuses_what_is_not_a_segment"
miri() {  # name target rustflags cargo-args...
  local name=$1 target=$2 flags=$3; shift 3
  RUSTFLAGS="$flags" CARGO_TARGET_DIR=$T/miri MIRIFLAGS="-Zmiri-env-forward=RAYON_NUM_THREADS" RAYON_NUM_THREADS=1 \
    timeout ${MIRI_TIMEOUT:-1800} cargo +nightly miri test --target $target "$@" -- --exact --test-threads=1 > $L.miri 2>&1
  local rc=$?
  say "miri $name $* rc=$rc :: $(grep -E '^test result|Undefined Behavior|unsupported operation' $L.miri | head -2 | tr '\n' ' ')"
  [ $rc -ne 0 ] && grep -E -A12 "Undefined Behavior|unsupported operation|panicked" $L.miri | head -30 >> $L
}
for cfg in "x86:x86_64-unknown-linux-gnu:" "avx2:x86_64-unknown-linux-gnu:-C target-feature=+avx2,+fma,+f16c,+sse4.2,+popcnt" "neon:aarch64-unknown-linux-gnu:"; do
  IFS=: read name target flags <<< "$cfg"
  for t in $LIB; do miri $name $target "$flags" --lib $t; done
  for it in $INT; do miri $name $target "$flags" --test ${it%%:*} ${it#*:}; done
done
say "sanitize done"
