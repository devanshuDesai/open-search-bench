#!/bin/sh
# Build the kernel lab, run it, and append the result line to the log: lab/vec/k.sh <dataset> [veclab args]
# The lab is in the proven repository: PROVEN_LAB (default: a proven checkout beside this one, ../proven/lab).
export RUSTUP_HOME=/Volumes/ExternalData/XDG/rustup CARGO_HOME=/Volumes/ExternalData/XDG/cargo PATH=/Volumes/ExternalData/XDG/cargo/bin:$PATH
root=$(cd "$(dirname "$0")/../.." && pwd); ds=$1; shift
lab=${PROVEN_LAB:-$root/../proven/lab}
(cd "$lab" && cargo build --release 2>&1 | grep -E '^(warning|error)' -A6 | head -40)
out=$("$lab/target/release/veclab" "$root/data/vec/$ds" "$@") || exit 1
printf '%s\tkernel\t%s\t%s\n' "$(date +%Y-%m-%dT%H:%M:%S)" "$ds" "$(echo "$out" | tr ' ' '\t')" >> "$root/research/vec/results/log.tsv"
echo "$out"
