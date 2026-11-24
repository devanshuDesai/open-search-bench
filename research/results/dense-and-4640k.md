| workload | queries | bitbm25 ms total | Tantivy ms total | ratio of totals | geomean ratio | median us (b / T) | p99 ms (b / T) | k-instr (b / T) | bitbm25 faster on |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| and top | 10 | 10.8 | 7.8 | 0.72 | 0.71 | 743 / 560 | 1.98 / 1.33 | 24212 / 17343 | 3/10 |
| and count | 10 | 1.0 | 114.6 | 113.20 | 62.56 | 47 / 13245 | 0.26 / 14.29 | 1739 / 142647 | 9/10 |
