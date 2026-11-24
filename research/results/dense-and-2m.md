| workload | queries | bitbm25 ms total | Tantivy ms total | ratio of totals | geomean ratio | median us (b / T) | p99 ms (b / T) | k-instr (b / T) | bitbm25 faster on |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| and top | 10 | 6.7 | 4.3 | 0.64 | 0.68 | 426 / 355 | 1.30 / 0.86 | 14571 / 9507 | 3/10 |
| and count | 10 | 0.4 | 50.3 | 111.91 | 64.19 | 21 / 5734 | 0.11 / 6.20 | 789 / 62577 | 9/10 |
