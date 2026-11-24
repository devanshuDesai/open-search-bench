| workload | queries | bitbm25 ms total | Tantivy ms total | ratio of totals | geomean ratio | median us (b / T) | p99 ms (b / T) | k-instr (b / T) | bitbm25 faster on |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| and top | 10 | 9.4 | 10.4 | 1.10 | 0.73 | 622 / 442 | 1.38 / 3.41 | 21283 / 21316 | 2/10 |
| and count | 10 | 0.8 | 108.9 | 143.96 | 63.66 | 52 / 10844 | 0.12 / 14.19 | 1366 / 136474 | 9/10 |
