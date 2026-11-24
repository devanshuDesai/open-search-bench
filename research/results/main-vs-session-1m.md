# bitbm25 main (39367f4) against the session kernel (3462398), Wikipedia 1M

Same 1M rows, whitespace analyzer, same 302 ParadeDB query texts and 300 spans, top-10, best of 5 passes,
two alternating runs (they agree within 0.1% in instructions). main has no positions, so it runs ORs and
ANDs only. Machine load 9-15, so instructions are the stable column. Tools: `examples/labmain.rs` in a
detached worktree of main (/Volumes/ExternalData/tmp-bitbm25-main), and `lab bench` on `wiki-1m.v6.idx`.

| workload | main mean ms | session mean ms | speed-up | main p99 ms | session p99 ms | main k-instr | session k-instr | instr ratio |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| or top | 0.168 | 0.080 | 2.1x | 0.445 | 0.54 | 1718 | 1018 | 1.69x |
| or count | 0.049 | 0.039 | 1.25x | 0.080 | 0.116 | 784 | 855 | 0.92x |
| and top | 0.127 | 0.066 | 1.9x | 0.61 | 0.208 | 1242 | 875 | 1.42x |
| and count | 0.116 | 0.040 | 2.9x | 0.53 | 0.113 | 1188 | 678 | 1.75x |
| span-or top | 1.34 | 0.333 | 4.0x | 13.0 | 1.78 | 15135 | 4198 | 3.6x |
| span-or count | 0.096 | 0.101 | 0.95x | 0.160 | 0.262 | 2355 | 2115 | 1.11x |
| span-and top | 0.150 | 0.079 | 1.9x | 0.87 | 0.41 | 1605 | 940 | 1.71x |
| span-and count | 0.130 | 0.050 | 2.6x | 0.73 | 0.20 | 1501 | 804 | 1.87x |

Index: main 796.2 MB without positions; session 294.5 MB without positions (2.7x smaller), 698 MB with them.
Build: main 46.2 s on one builder, 1.35 GB peak RSS; session 32.5 s on 4 threads, 1.08 GB peak RSS.
