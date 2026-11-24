| workload | queries | bitbm25 ms total | Tantivy ms total | ratio of totals | geomean ratio | median us (b / T) | p99 ms (b / T) | k-instr (b / T) | bitbm25 faster on |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| and top | 10 | 4.9 | 2.8 | 0.58 | 0.64 | 301 / 187 | 0.91 / 0.65 | 9956 / 5911 | 2/10 |
| and count | 10 | 0.2 | 25.3 | 103.28 | 62.46 | 13 / 2877 | 0.05 / 3.15 | 416 / 31169 | 9/10 |
