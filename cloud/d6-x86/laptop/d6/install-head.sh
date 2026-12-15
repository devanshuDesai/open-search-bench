#!/bin/zsh
# D6 (staged by piece-es-d, not run): the head side's install. `pre` (741d794) and `prev` (348c6ff,
# lead decision 13: the decisive gate covers waves 2-4 against G2's two baselines) reuse G2's installs
# in gate-wave (pg-741d794, pg-348c6ff, each with its wave.commit). Usage: install.sh <head commit>
set -e
export CARGO_HOME=/Volumes/ExternalData/XDG/cargo RUSTUP_HOME=/Volumes/ExternalData/XDG/rustup PGRX_HOME=/Volumes/ExternalData/XDG/pgrx-w2
export PATH=/Volumes/ExternalData/XDG/rustup/toolchains/stable-aarch64-apple-darwin/bin:$CARGO_HOME/bin:$PATH
c=${1:?usage: install.sh <head commit>}
D=/Volumes/ExternalData/gate-esd/d6
c=$(git -C /Volumes/ExternalData/repos/bitbm25-esd rev-parse --verify "$c^{commit}")
[ -d $D/src-${c:0:7} ] || git -C /Volumes/ExternalData/repos/bitbm25-esd worktree add -q --detach $D/src-${c:0:7} $c
for p in /Volumes/ExternalData/gate-wave/pg-741d794 /Volumes/ExternalData/gate-wave/pg-348c6ff; do
  [ -f $p/wave.commit ] || { echo "$p: no wave.commit"; exit 1; }
done
cd /Volumes/ExternalData/repos/open-search-bench-es
echo "== head ${c:0:7} $(rustc -V) $(date)"
UV_CACHE_DIR=/Volumes/ExternalData/XDG/uv-cache uv run --offline python -c "
import pathlib
from bench import wave
s = wave.Side('head', pathlib.Path('$D/pg-${c:0:7}'), pathlib.Path('$D/data-head'), '$c')
wave.install(s, pathlib.Path('$D/src-${c:0:7}'))
" > $D/install-${c:0:7}.log 2>&1
echo "   ok: $(cat $D/pg-${c:0:7}/wave.commit)"
