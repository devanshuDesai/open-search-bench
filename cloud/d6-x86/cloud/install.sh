#!/bin/bash
# cloud copy of laptop/d6/install-head.sh: one side's install via bench.wave's `install`
# (a copy of the release 18.7 install, the worktree's pg_bitbm25 built into it, wave.commit written).
# Usage: install.sh <commit>   (worktree /home/dev/wb/src-<c7>, install /home/dev/wb/d6/pg-<c7>)
set -e
. /home/dev/env.sh
c=$(git -C /home/dev/bitbm25 rev-parse --verify "${1:?usage: install.sh <commit>}^{commit}")
c7=$(echo $c | cut -c1-7) D=/home/dev/wb/d6
cd /home/user/open-search-bench
echo "== ${c7} $(rustc -V) RUSTFLAGS=${RUSTFLAGS-unset} $(date)"
uv run --offline python -c "
import pathlib
from bench import wave
s = wave.Side('x', pathlib.Path('$D/pg-$c7'), pathlib.Path('$D/data-unused'), '$c')
wave.install(s, pathlib.Path('/home/dev/wb/src-$c7'))
" > $D/install-$c7.log 2>&1
echo "   ok: $(cat $D/pg-$c7/wave.commit) $(date)"
