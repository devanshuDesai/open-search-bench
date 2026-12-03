## Pages a query reads (cohere-1m; recall on the first half of the queries, which the cache model counts)

| engine | setting | queries | recall | pages a query | index | table | TOAST | distinct pages read (MiB) |
|---|---|---|---|---|---|---|---|---|
| proven | probes=64 | 1000 | 0.9070 | 658 | 608 | 13 | 37 | 637 |
| proven | probes=128 | 1000 | 0.9446 | 822 | 772 | 13 | 37 | 658 |
| proven | probes=256 | 1000 | 0.9692 | 1,058 | 1,008 | 13 | 37 | 671 |
| proven | probes=512 | 1000 | 0.9856 | 1,406 | 1,356 | 13 | 36 | 679 |
| proven | probes=1024 | 1000 | 0.9944 | 1,914 | 1,864 | 13 | 36 | 682 |
| pgvector HNSW | ef_search=40 | 1000 | 0.9458 | 1,039 | 1,000 | 10 | 29 | 2,851 |
| pgvector HNSW | ef_search=80 | 1000 | 0.9710 | 1,747 | 1,708 | 10 | 29 | 3,417 |
| pgvector HNSW | ef_search=160 | 1000 | 0.9866 | 3,148 | 3,110 | 10 | 29 | 3,816 |
| pgvector HNSW | ef_search=320 | 1000 | 0.9966 | 5,794 | 5,755 | 10 | 29 | 3,993 |
| pgvector HNSW | ef_search=640 | 1000 | 0.9982 | 10,637 | 10,598 | 10 | 29 | 4,045 |
| VectorChord | probes=10,epsilon=1.9 | 1000 | 0.8154 | 289 | 251 | 10 | 29 | 647 |
| VectorChord | probes=20,epsilon=1.9 | 1000 | 0.8856 | 453 | 414 | 10 | 29 | 662 |
| VectorChord | probes=40,epsilon=1.9 | 1000 | 0.9342 | 773 | 735 | 10 | 29 | 669 |
| VectorChord | probes=80,epsilon=1.9 | 1000 | 0.9684 | 1,401 | 1,362 | 10 | 29 | 675 |
| VectorChord | probes=160,epsilon=1.9 | 1000 | 0.9862 | 2,613 | 2,574 | 10 | 29 | 679 |
| VectorChord | probes=320,epsilon=1.9 | 1000 | 0.9932 | 4,923 | 4,885 | 10 | 29 | 681 |
| PRISM | nprobe=10 | 1000 | 0.8622 | 260 | 127 | 39 | 95 | 576 |
| PRISM | nprobe=20 | 1000 | 0.9136 | 397 | 251 | 43 | 103 | 619 |
| PRISM | nprobe=40 | 1000 | 0.9578 | 638 | 480 | 46 | 111 | 650 |
| PRISM | nprobe=80 | 1000 | 0.9808 | 1,061 | 892 | 50 | 119 | 677 |
| PRISM | nprobe=160 | 1000 | 0.9948 | 1,895 | 1,714 | 54 | 127 | 701 |
| pgvectorscale | list=50,rescore=25 | 1000 | 0.9392 | 2,825 | 2,706 | 34 | 85 | 993 |
| pgvectorscale | list=100,rescore=50 | 1000 | 0.9710 | 4,782 | 4,586 | 59 | 137 | 1,160 |
| pgvectorscale | list=100,rescore=100 | 1000 | 0.9882 | 6,106 | 5,761 | 108 | 237 | 1,454 |
| pgvectorscale | list=200,rescore=200 | 1000 | 0.9948 | 10,630 | 9,990 | 206 | 434 | 1,930 |
| pgvectorscale | list=400,rescore=400 | 1000 | 0.9988 | 18,219 | 17,000 | 396 | 823 | 2,604 |

How full the frozen cache is from the training half alone (below 100%, frozen and lru leave the rest empty):

| engine | setting | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | probes=64 | 100% | 95% | 47% | 24% |
| proven | probes=128 | 100% | 100% | 50% | 25% |
| proven | probes=256 | 100% | 100% | 52% | 26% |
| proven | probes=512 | 100% | 100% | 53% | 27% |
| proven | probes=1024 | 100% | 100% | 54% | 27% |
| pgvector HNSW | ef_search=40 | 100% | 100% | 100% | 98% |
| pgvector HNSW | ef_search=80 | 100% | 100% | 100% | 100% |
| pgvector HNSW | ef_search=160 | 100% | 100% | 100% | 100% |
| pgvector HNSW | ef_search=320 | 100% | 100% | 100% | 100% |
| pgvector HNSW | ef_search=640 | 100% | 100% | 100% | 100% |
| VectorChord | probes=10,epsilon=1.9 | 100% | 82% | 41% | 20% |
| VectorChord | probes=20,epsilon=1.9 | 100% | 85% | 43% | 21% |
| VectorChord | probes=40,epsilon=1.9 | 100% | 87% | 44% | 22% |
| VectorChord | probes=80,epsilon=1.9 | 100% | 88% | 44% | 22% |
| VectorChord | probes=160,epsilon=1.9 | 100% | 89% | 44% | 22% |
| VectorChord | probes=320,epsilon=1.9 | 100% | 89% | 45% | 22% |
| PRISM | nprobe=10 | 100% | 79% | 40% | 20% |
| PRISM | nprobe=20 | 100% | 89% | 44% | 22% |
| PRISM | nprobe=40 | 100% | 95% | 47% | 24% |
| PRISM | nprobe=80 | 100% | 99% | 50% | 25% |
| PRISM | nprobe=160 | 100% | 100% | 51% | 26% |
| pgvectorscale | list=50,rescore=25 | 100% | 100% | 85% | 42% |
| pgvectorscale | list=100,rescore=50 | 100% | 100% | 94% | 47% |
| pgvectorscale | list=100,rescore=100 | 100% | 100% | 100% | 55% |
| pgvectorscale | list=200,rescore=200 | 100% | 100% | 100% | 70% |
| pgvectorscale | list=400,rescore=400 | 100% | 100% | 100% | 93% |

## Misses a query, by setting (frozen, uniform, ranked, lru)

| engine | setting | recall | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|---|
| proven | probes=64 | 0.9070 | 112 / 112 / 112 / 140 | 55 / 55 / 51 / 49 | 55 / 48 / 12 / 39 | 55 / 34 / 8 / 39 |
| proven | probes=128 | 0.9446 | 128 / 128 / 128 / 169 | 53 / 53 / 53 / 53 | 53 / 46 / 12 / 37 | 53 / 33 / 8 / 37 |
| proven | probes=256 | 0.9692 | 141 / 141 / 141 / 195 | 55 / 55 / 55 / 55 | 50 / 44 / 12 / 35 | 50 / 31 / 8 / 35 |
| proven | probes=512 | 0.9856 | 154 / 154 / 154 / 223 | 56 / 56 / 56 / 56 | 47 / 42 / 12 / 34 | 47 / 30 / 8 / 34 |
| proven | probes=1024 | 0.9944 | 164 / 164 / 164 / 243 | 55 / 55 / 55 / 57 | 45 / 40 / 12 / 33 | 45 / 28 / 8 / 33 |
| pgvector HNSW | ef_search=40 | 0.9458 | 738 / 738 / 738 / 833 | 639 / 639 / 639 / 717 | 500 / 500 / 500 / 541 | 299 / 298 / 293 / 290 |
| pgvector HNSW | ef_search=80 | 0.9710 | 1,264 / 1,264 / 1,264 / 1,457 | 1,073 / 1,073 / 1,073 / 1,256 | 820 / 820 / 820 / 948 | 476 / 476 / 476 / 496 |
| pgvector HNSW | ef_search=160 | 0.9866 | 2,295 / 2,295 / 2,295 / 2,695 | 1,920 / 1,920 / 1,920 / 2,322 | 1,418 / 1,418 / 1,418 / 1,735 | 769 / 769 / 769 / 900 |
| pgvector HNSW | ef_search=320 | 0.9966 | 4,252 / 4,252 / 4,252 / 5,052 | 3,512 / 3,512 / 3,512 / 4,363 | 2,534 / 2,534 / 2,534 / 3,247 | 1,290 / 1,290 / 1,290 / 1,648 |
| pgvector HNSW | ef_search=640 | 0.9982 | 7,874 / 7,874 / 7,874 / 9,410 | 6,462 / 6,462 / 6,462 / 8,162 | 4,573 / 4,573 / 4,573 / 6,094 | 2,239 / 2,239 / 2,239 / 3,041 |
| VectorChord | probes=10,epsilon=1.9 | 0.8154 | 85 / 85 / 85 / 94 | 67 / 66 / 58 / 60 | 67 / 61 / 51 / 58 | 67 / 53 / 38 / 58 |
| VectorChord | probes=20,epsilon=1.9 | 0.8856 | 79 / 79 / 79 / 97 | 65 / 64 / 55 / 60 | 65 / 60 / 49 / 58 | 65 / 51 / 37 / 58 |
| VectorChord | probes=40,epsilon=1.9 | 0.9342 | 75 / 75 / 75 / 94 | 62 / 62 / 54 / 60 | 62 / 58 / 48 / 57 | 62 / 49 / 36 / 57 |
| VectorChord | probes=80,epsilon=1.9 | 0.9684 | 73 / 73 / 73 / 86 | 62 / 62 / 58 / 60 | 62 / 58 / 52 / 57 | 62 / 49 / 40 / 57 |
| VectorChord | probes=160,epsilon=1.9 | 0.9862 | 72 / 72 / 72 / 80 | 62 / 62 / 62 / 60 | 62 / 58 / 56 / 57 | 62 / 49 / 44 / 57 |
| VectorChord | probes=320,epsilon=1.9 | 0.9932 | 72 / 72 / 72 / 76 | 62 / 62 / 62 / 60 | 62 / 58 / 56 / 57 | 62 / 49 / 44 / 57 |
| PRISM | nprobe=10 | 0.8622 | 80 / 80 / 80 / 93 | 54 / 53 / 35 / 45 | 54 / 45 / 30 / 44 | 54 / 31 / 21 / 44 |
| PRISM | nprobe=20 | 0.9136 | 84 / 84 / 84 / 124 | 51 / 50 / 38 / 45 | 51 / 43 / 33 / 42 | 51 / 29 / 22 / 42 |
| PRISM | nprobe=40 | 0.9578 | 103 / 103 / 103 / 160 | 48 / 48 / 41 / 45 | 48 / 41 / 35 / 42 | 48 / 28 / 24 / 42 |
| PRISM | nprobe=80 | 0.9808 | 124 / 124 / 124 / 197 | 48 / 48 / 47 / 47 | 48 / 41 / 38 / 43 | 48 / 28 / 26 / 43 |
| PRISM | nprobe=160 | 0.9948 | 140 / 140 / 140 / 233 | 51 / 51 / 51 / 50 | 49 / 43 / 41 / 45 | 49 / 29 / 28 / 45 |
| pgvectorscale | list=50,rescore=25 | 0.9392 | 1,474 / 1,474 / 1,474 / 1,705 | 539 / 539 / 539 / 718 | 36 / 34 / 31 / 32 | 36 / 25 / 22 / 32 |
| pgvectorscale | list=100,rescore=50 | 0.9710 | 2,523 / 2,523 / 2,523 / 2,973 | 914 / 914 / 914 / 1,259 | 54 / 53 / 52 / 52 | 54 / 38 / 37 / 51 |
| pgvectorscale | list=100,rescore=100 | 0.9882 | 3,279 / 3,279 / 3,279 / 3,930 | 1,249 / 1,249 / 1,249 / 1,773 | 95 / 95 / 95 / 95 | 89 / 66 / 66 / 83 |
| pgvectorscale | list=200,rescore=200 | 0.9948 | 5,767 / 5,767 / 5,767 / 7,125 | 2,207 / 2,207 / 2,207 / 3,273 | 177 / 177 / 177 / 180 | 146 / 118 / 118 / 128 |
| pgvectorscale | list=400,rescore=400 | 0.9988 | 10,063 / 10,063 / 10,063 / 13,301 | 3,923 / 3,923 / 3,923 / 6,054 | 331 / 331 / 331 / 351 | 219 / 209 / 209 / 204 |

Where the misses are (ranked cache): index / table / TOAST (TOAST index and TOAST table), a query.

| engine | setting | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | probes=64 | 80 / 10 / 22 | 30 / 5 / 16 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=128 | 93 / 11 / 23 | 32 / 5 / 17 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=256 | 105 / 12 / 24 | 33 / 5 / 17 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=512 | 117 / 12 / 25 | 33 / 6 / 18 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=1024 | 125 / 13 / 26 | 31 / 6 / 18 | 0 / 0 / 12 | 0 / 0 / 8 |
| pgvector HNSW | ef_search=40 | 709 / 10 / 20 | 611 / 9 / 19 | 475 / 7 / 17 | 279 / 5 / 10 |
| pgvector HNSW | ef_search=80 | 1,234 / 10 / 20 | 1,044 / 10 / 20 | 792 / 9 / 19 | 454 / 6 / 16 |
| pgvector HNSW | ef_search=160 | 2,265 / 10 / 20 | 1,890 / 10 / 20 | 1,388 / 10 / 20 | 743 / 9 / 18 |
| pgvector HNSW | ef_search=320 | 4,222 / 10 / 20 | 3,483 / 10 / 20 | 2,504 / 10 / 20 | 1,260 / 10 / 20 |
| pgvector HNSW | ef_search=640 | 7,844 / 10 / 20 | 6,432 / 10 / 20 | 4,543 / 10 / 20 | 2,209 / 10 / 20 |
| VectorChord | probes=10,epsilon=1.9 | 63 / 7 / 16 | 48 / 0 / 10 | 41 / 0 / 10 | 28 / 0 / 10 |
| VectorChord | probes=20,epsilon=1.9 | 56 / 7 / 17 | 46 / 0 / 10 | 39 / 0 / 10 | 27 / 0 / 10 |
| VectorChord | probes=40,epsilon=1.9 | 51 / 7 / 17 | 44 / 0 / 10 | 38 / 0 / 10 | 26 / 0 / 10 |
| VectorChord | probes=80,epsilon=1.9 | 49 / 7 / 17 | 43 / 5 / 10 | 37 / 5 / 10 | 25 / 5 / 10 |
| VectorChord | probes=160,epsilon=1.9 | 48 / 7 / 17 | 43 / 5 / 14 | 37 / 5 / 14 | 25 / 5 / 14 |
| VectorChord | probes=320,epsilon=1.9 | 48 / 7 / 17 | 43 / 5 / 14 | 37 / 5 / 14 | 25 / 5 / 14 |
| PRISM | nprobe=10 | 32 / 6 / 42 | 0 / 0 / 35 | 0 / 0 / 30 | 0 / 0 / 21 |
| PRISM | nprobe=20 | 30 / 7 / 47 | 0 / 0 / 38 | 0 / 0 / 33 | 0 / 0 / 22 |
| PRISM | nprobe=40 | 32 / 14 / 56 | 0 / 0 / 41 | 0 / 0 / 35 | 0 / 0 / 24 |
| PRISM | nprobe=80 | 29 / 25 / 70 | 1 / 1 / 45 | 0 / 0 / 38 | 0 / 0 / 26 |
| PRISM | nprobe=160 | 20 / 35 / 84 | 1 / 1 / 48 | 0 / 0 / 41 | 0 / 0 / 28 |
| pgvectorscale | list=50,rescore=25 | 1,373 / 34 / 68 | 437 / 34 / 68 | 0 / 0 / 31 | 0 / 0 / 22 |
| pgvectorscale | list=100,rescore=50 | 2,346 / 59 / 118 | 737 / 59 / 118 | 0 / 0 / 52 | 0 / 0 / 37 |
| pgvectorscale | list=100,rescore=100 | 2,954 / 108 / 217 | 924 / 108 / 217 | 0 / 0 / 95 | 0 / 0 / 66 |
| pgvectorscale | list=200,rescore=200 | 5,147 / 206 / 414 | 1,588 / 205 / 414 | 0 / 0 / 177 | 0 / 0 / 118 |
| pgvectorscale | list=400,rescore=400 | 8,864 / 396 / 803 | 2,724 / 396 / 803 | 0 / 0 / 331 | 0 / 0 / 209 |

## At recall 0.95 (interpolated between settings)

Misses a query, frozen / uniform / ranked / lru:

| engine | pages a query | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | 874 | 131 / 131 / 131 / 174 | 54 / 54 / 54 / 53 | 52 / 46 / 12 / 37 | 52 / 32 / 8 / 37 |
| pgvector HNSW | 1,157 | 826 / 826 / 826 / 937 | 712 / 712 / 712 / 807 | 553 / 553 / 553 / 609 | 329 / 327 / 323 / 324 |
| VectorChord | 1,063 | 74 / 74 / 74 / 90 | 62 / 62 / 56 / 60 | 62 / 58 / 50 / 57 | 62 / 49 / 38 / 57 |
| PRISM | 595 | 99 / 99 / 99 / 154 | 48 / 48 / 41 / 45 | 48 / 41 / 35 / 42 | 48 / 28 / 24 / 42 |
| pgvectorscale | 3,489 | 1,830 / 1,830 / 1,830 / 2,135 | 666 / 666 / 666 / 902 | 42 / 41 / 38 / 39 | 42 / 29 / 27 / 39 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s), lru cache: serial (upper bound) / steps (list indexes, lower bound):

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 13.95 / 0.76 | 4.26 / 0.45 | 2.94 / 0.40 | 2.94 / 0.40 |
| pgvector HNSW | 74.96 | 64.57 | 48.69 | 25.94 |
| VectorChord | 7.23 / 0.55 | 4.77 / 0.47 | 4.57 / 0.45 | 4.57 / 0.45 |
| PRISM | 12.30 / 0.70 | 3.63 / 0.30 | 3.36 / 0.25 | 3.36 / 0.25 |
| pgvectorscale | 170.83 | 72.17 | 3.12 | 3.09 |

## At recall 0.97 (interpolated between settings)

Misses a query, frozen / uniform / ranked / lru:

| engine | pages a query | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | 1,075 | 142 / 142 / 142 / 197 | 55 / 55 / 55 / 55 | 50 / 44 / 12 / 35 | 50 / 31 / 8 / 35 |
| pgvector HNSW | 1,719 | 1,243 / 1,243 / 1,243 / 1,432 | 1,056 / 1,056 / 1,056 / 1,235 | 807 / 807 / 807 / 932 | 469 / 469 / 469 / 487 |
| VectorChord | 1,510 | 73 / 73 / 73 / 86 | 62 / 62 / 58 / 60 | 62 / 58 / 52 / 57 | 62 / 49 / 40 / 57 |
| PRISM | 862 | 114 / 114 / 114 / 180 | 48 / 48 / 44 / 47 | 48 / 41 / 37 / 43 | 48 / 28 / 25 / 43 |
| pgvectorscale | 4,720 | 2,490 / 2,490 / 2,490 / 2,933 | 902 / 902 / 902 / 1,242 | 53 / 52 / 51 / 51 | 53 / 37 / 37 / 50 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s), lru cache: serial (upper bound) / steps (list indexes, lower bound):

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 15.73 / 0.81 | 4.40 / 0.46 | 2.80 / 0.39 | 2.80 / 0.39 |
| pgvector HNSW | 114.57 | 98.76 | 74.52 | 38.99 |
| VectorChord | 6.87 / 0.53 | 4.77 / 0.47 | 4.57 / 0.45 | 4.57 / 0.45 |
| PRISM | 14.38 / 0.77 | 3.72 / 0.31 | 3.41 / 0.24 | 3.41 / 0.24 |
| pgvectorscale | 234.66 | 99.39 | 4.10 | 4.00 |

## At recall 0.99 (interpolated between settings)

Misses a query, frozen / uniform / ranked / lru:

| engine | pages a query | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | 1,660 | 159 / 159 / 159 / 233 | 55 / 55 / 55 / 56 | 46 / 41 / 12 / 33 | 46 / 29 / 8 / 33 |
| pgvector HNSW | 4,048 | 2,960 / 2,960 / 2,960 / 3,496 | 2,462 / 2,462 / 2,462 / 3,016 | 1,797 / 1,797 / 1,797 / 2,249 | 946 / 946 / 946 / 1,154 |
| VectorChord | 3,867 | 72 / 72 / 72 / 78 | 62 / 62 / 62 / 60 | 62 / 58 / 56 / 57 | 62 / 49 / 44 / 57 |
| PRISM | 1,609 | 134 / 134 / 134 / 221 | 50 / 50 / 49 / 49 | 49 / 42 / 40 / 44 | 49 / 29 / 27 / 44 |
| pgvectorscale | 7,340 | 3,958 / 3,958 / 3,958 / 4,802 | 1,510 / 1,510 / 1,510 / 2,182 | 117 / 117 / 117 / 118 | 105 / 80 / 80 / 95 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s), lru cache: serial (upper bound) / steps (list indexes, lower bound):

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 18.63 / 0.90 | 4.51 / 0.46 | 2.65 / 0.38 | 2.65 / 0.38 |
| pgvector HNSW | 279.70 | 241.30 | 179.94 | 92.31 |
| VectorChord | 6.24 / 0.51 | 4.79 / 0.47 | 4.59 / 0.45 | 4.59 / 0.45 |
| PRISM | 17.68 / 0.87 | 3.93 / 0.31 | 3.56 / 0.23 | 3.56 / 0.23 |
| pgvectorscale | 384.13 | 174.54 | 9.45 | 7.61 |
