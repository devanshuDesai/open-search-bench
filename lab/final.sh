#!/bin/zsh
# The comparison tables of research/REPORT.md: bitbm25's lab against native Tantivy on every index
# pair, at k = 10 (and 100 and 1000 on 1M Wikipedia), plus TIN-style conjunctions of stopwords.
# Run with nothing else on the machine; writes research/results/*.md.
set -e
cd ${0:A:h}/..
export LAB=${LAB:-indexes/lab/lab-final}
out=research/results
mkdir -p $out
run() { # name, kernel index, tantivy index, queries, [K]
  echo "== $1" >&2
  K=${5:-10} uv run python lab/compare.py indexes/lab/$2 indexes/tantivy-native/$3 data/lab/$4 5 > $out/$1.md
}
run wiki-1m wiki-1m.v6.idx wiki-1m paradedb-wikipedia.queries.tsv
run wiki-1m-k100 wiki-1m.v6.idx wiki-1m paradedb-wikipedia.queries.tsv 100
run wiki-1m-k1000 wiki-1m.v6.idx wiki-1m paradedb-wikipedia.queries.tsv 1000
run wiki-2m wiki-2m.v6.idx wiki-full paradedb-wikipedia.queries.tsv
run wiki-4640k wiki-4640k.v6.idx wiki-4640k paradedb-wikipedia.queries.tsv
run msm-5m msm-5m.v6.idx msm-5m msmarco-5000000.queries.tsv
for size in "1m wiki-1m" "2m wiki-full" "4640k wiki-4640k"; do
  set -- ${=size}
  run dense-and-$1 wiki-$1.v6.idx $2 dense-and.queries.tsv
done
run dense-and-msm-5m msm-5m.v6.idx msm-5m dense-and.queries.tsv
