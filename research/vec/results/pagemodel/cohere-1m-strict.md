## Pages a query reads (cohere-1m, 1000 queries a setting)

| engine | setting | recall | pages a query | index | table | TOAST | distinct pages seen (MB) |
|---|---|---|---|---|---|---|---|
| proven | probes=64 | 0.9037 | 658 | 608 | 13 | 37 | 637 |
| proven | probes=128 | 0.9439 | 822 | 772 | 13 | 37 | 658 |
| proven | probes=256 | 0.9698 | 1,058 | 1,008 | 13 | 37 | 671 |
| proven | probes=512 | 0.9859 | 1,406 | 1,356 | 13 | 36 | 679 |
| proven | probes=1024 | 0.9948 | 1,914 | 1,864 | 13 | 36 | 682 |
| pgvector HNSW | ef_search=40 | 0.9384 | 1,039 | 1,000 | 10 | 29 | 2,851 |
| pgvector HNSW | ef_search=80 | 0.9668 | 1,747 | 1,708 | 10 | 29 | 3,417 |
| pgvector HNSW | ef_search=160 | 0.9827 | 3,148 | 3,110 | 10 | 29 | 3,816 |
| pgvector HNSW | ef_search=320 | 0.9936 | 5,794 | 5,755 | 10 | 29 | 3,993 |
| pgvector HNSW | ef_search=640 | 0.9968 | 10,637 | 10,598 | 10 | 29 | 4,045 |
| VectorChord | probes=10,epsilon=1.9 | 0.8199 | 289 | 251 | 10 | 29 | 647 |
| VectorChord | probes=20,epsilon=1.9 | 0.8882 | 453 | 414 | 10 | 29 | 662 |
| VectorChord | probes=40,epsilon=1.9 | 0.9350 | 773 | 735 | 10 | 29 | 669 |
| VectorChord | probes=80,epsilon=1.9 | 0.9684 | 1,401 | 1,362 | 10 | 29 | 675 |
| VectorChord | probes=160,epsilon=1.9 | 0.9867 | 2,613 | 2,574 | 10 | 29 | 679 |
| VectorChord | probes=320,epsilon=1.9 | 0.9943 | 4,923 | 4,885 | 10 | 29 | 681 |
| PRISM | nprobe=10 | 0.8549 | 260 | 127 | 39 | 95 | 576 |
| PRISM | nprobe=20 | 0.9118 | 397 | 251 | 43 | 103 | 619 |
| PRISM | nprobe=40 | 0.9542 | 638 | 480 | 46 | 111 | 650 |
| PRISM | nprobe=80 | 0.9803 | 1,061 | 892 | 50 | 119 | 677 |
| PRISM | nprobe=160 | 0.9948 | 1,895 | 1,714 | 54 | 127 | 701 |
| pgvectorscale | list=50,rescore=25 | 0.9379 | 2,825 | 2,706 | 34 | 85 | 993 |
| pgvectorscale | list=100,rescore=50 | 0.9711 | 4,782 | 4,586 | 59 | 137 | 1,160 |
| pgvectorscale | list=100,rescore=100 | 0.9865 | 6,106 | 5,761 | 108 | 237 | 1,454 |
| pgvectorscale | list=200,rescore=200 | 0.9947 | 10,630 | 9,990 | 206 | 434 | 1,930 |
| pgvectorscale | list=400,rescore=400 | 0.9981 | 18,219 | 17,000 | 396 | 823 | 2,604 |

## Misses a query, by cache size (second half of the queries; cache: the first half's most-read pages, nothing else cached)

| engine | setting | recall | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|---|---|
| proven | probes=64 | 0.9037 | 109 | 53 | 53 | 53 |
| proven | probes=128 | 0.9439 | 122 | 51 | 50 | 50 |
| proven | probes=256 | 0.9698 | 134 | 53 | 47 | 47 |
| proven | probes=512 | 0.9859 | 147 | 53 | 44 | 44 |
| proven | probes=1024 | 0.9948 | 156 | 53 | 43 | 43 |
| pgvector HNSW | ef_search=40 | 0.9384 | 732 | 634 | 495 | 299 |
| pgvector HNSW | ef_search=80 | 0.9668 | 1,257 | 1,068 | 814 | 475 |
| pgvector HNSW | ef_search=160 | 0.9827 | 2,290 | 1,921 | 1,419 | 774 |
| pgvector HNSW | ef_search=320 | 0.9936 | 4,249 | 3,520 | 2,545 | 1,300 |
| pgvector HNSW | ef_search=640 | 0.9968 | 7,873 | 6,487 | 4,615 | 2,272 |
| VectorChord | probes=10,epsilon=1.9 | 0.8199 | 82 | 67 | 67 | 67 |
| VectorChord | probes=20,epsilon=1.9 | 0.8882 | 78 | 63 | 63 | 63 |
| VectorChord | probes=40,epsilon=1.9 | 0.9350 | 74 | 62 | 62 | 62 |
| VectorChord | probes=80,epsilon=1.9 | 0.9684 | 72 | 61 | 61 | 61 |
| VectorChord | probes=160,epsilon=1.9 | 0.9867 | 72 | 61 | 61 | 61 |
| VectorChord | probes=320,epsilon=1.9 | 0.9943 | 71 | 61 | 61 | 61 |
| PRISM | nprobe=10 | 0.8549 | 80 | 54 | 54 | 54 |
| PRISM | nprobe=20 | 0.9118 | 83 | 51 | 51 | 51 |
| PRISM | nprobe=40 | 0.9542 | 104 | 48 | 48 | 48 |
| PRISM | nprobe=80 | 0.9803 | 125 | 47 | 47 | 47 |
| PRISM | nprobe=160 | 0.9948 | 140 | 50 | 49 | 49 |
| pgvectorscale | list=50,rescore=25 | 0.9379 | 1,451 | 533 | 36 | 36 |
| pgvectorscale | list=100,rescore=50 | 0.9711 | 2,498 | 907 | 54 | 54 |
| pgvectorscale | list=100,rescore=100 | 0.9865 | 3,249 | 1,240 | 95 | 90 |
| pgvectorscale | list=200,rescore=200 | 0.9947 | 5,733 | 2,207 | 177 | 147 |
| pgvectorscale | list=400,rescore=400 | 0.9981 | 10,002 | 3,922 | 333 | 224 |

Where the misses are: index / table / TOAST (TOAST index and TOAST table), a query.

| engine | setting | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|---|
| proven | probes=64 | 77 / 10 / 22 | 32 / 5 / 17 | 32 / 5 / 17 | 32 / 5 / 17 |
| proven | probes=128 | 87 / 11 / 24 | 30 / 5 / 17 | 28 / 5 / 17 | 28 / 5 / 17 |
| proven | probes=256 | 97 / 12 / 25 | 30 / 5 / 17 | 25 / 5 / 17 | 25 / 5 / 17 |
| proven | probes=512 | 110 / 12 / 25 | 30 / 6 / 18 | 23 / 5 / 16 | 23 / 5 / 16 |
| proven | probes=1024 | 118 / 13 / 25 | 29 / 6 / 18 | 21 / 5 / 16 | 21 / 5 / 16 |
| pgvector HNSW | ef_search=40 | 703 / 10 / 20 | 606 / 9 / 19 | 471 / 8 / 17 | 280 / 5 / 14 |
| pgvector HNSW | ef_search=80 | 1,227 / 10 / 20 | 1,038 / 10 / 20 | 786 / 9 / 19 | 452 / 6 / 16 |
| pgvector HNSW | ef_search=160 | 2,260 / 10 / 20 | 1,891 / 10 / 20 | 1,390 / 10 / 20 | 747 / 9 / 18 |
| pgvector HNSW | ef_search=320 | 4,219 / 10 / 20 | 3,490 / 10 / 20 | 2,515 / 10 / 20 | 1,270 / 10 / 20 |
| pgvector HNSW | ef_search=640 | 7,843 / 10 / 20 | 6,457 / 10 / 20 | 4,585 / 10 / 20 | 2,242 / 10 / 20 |
| VectorChord | probes=10,epsilon=1.9 | 59 / 7 / 16 | 49 / 5 / 14 | 49 / 5 / 14 | 49 / 5 / 14 |
| VectorChord | probes=20,epsilon=1.9 | 54 / 7 / 17 | 45 / 5 / 14 | 45 / 5 / 14 | 45 / 5 / 14 |
| VectorChord | probes=40,epsilon=1.9 | 50 / 7 / 17 | 44 / 5 / 14 | 44 / 5 / 14 | 44 / 5 / 14 |
| VectorChord | probes=80,epsilon=1.9 | 48 / 7 / 17 | 43 / 5 / 14 | 43 / 5 / 14 | 43 / 5 / 14 |
| VectorChord | probes=160,epsilon=1.9 | 47 / 7 / 17 | 43 / 5 / 14 | 43 / 5 / 14 | 43 / 5 / 14 |
| VectorChord | probes=320,epsilon=1.9 | 47 / 8 / 17 | 43 / 5 / 14 | 43 / 5 / 14 | 43 / 5 / 14 |
| PRISM | nprobe=10 | 33 / 6 / 41 | 16 / 2 / 36 | 16 / 2 / 36 | 16 / 2 / 36 |
| PRISM | nprobe=20 | 31 / 6 / 46 | 11 / 1 / 39 | 11 / 1 / 39 | 11 / 1 / 39 |
| PRISM | nprobe=40 | 35 / 13 / 56 | 5 / 1 / 42 | 5 / 1 / 42 | 5 / 1 / 42 |
| PRISM | nprobe=80 | 33 / 24 / 69 | 2 / 1 / 44 | 2 / 1 / 44 | 2 / 1 / 44 |
| PRISM | nprobe=160 | 22 / 35 / 83 | 1 / 1 / 48 | 1 / 1 / 47 | 1 / 1 / 47 |
| pgvectorscale | list=50,rescore=25 | 1,349 / 34 / 68 | 431 / 34 / 68 | 0 / 2 / 33 | 0 / 2 / 33 |
| pgvectorscale | list=100,rescore=50 | 2,321 / 59 / 118 | 730 / 59 / 118 | 0 / 1 / 53 | 0 / 1 / 53 |
| pgvectorscale | list=100,rescore=100 | 2,924 / 108 / 217 | 915 / 108 / 217 | 0 / 0 / 94 | 0 / 0 / 90 |
| pgvectorscale | list=200,rescore=200 | 5,113 / 206 / 414 | 1,587 / 206 / 414 | 0 / 0 / 177 | 0 / 0 / 147 |
| pgvectorscale | list=400,rescore=400 | 8,803 / 396 / 803 | 2,723 / 396 / 803 | 0 / 0 / 333 | 0 / 0 / 224 |

How full the cache is: pages the first half read, as a share of the budget (below 100%, the model's cache is not full).

| engine | setting | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|---|
| proven | probes=64 | 100% | 95% | 48% | 24% |
| proven | probes=128 | 100% | 100% | 51% | 25% |
| proven | probes=256 | 100% | 100% | 53% | 26% |
| proven | probes=512 | 100% | 100% | 54% | 27% |
| proven | probes=1024 | 100% | 100% | 55% | 27% |
| pgvector HNSW | ef_search=40 | 100% | 100% | 100% | 98% |
| pgvector HNSW | ef_search=80 | 100% | 100% | 100% | 100% |
| pgvector HNSW | ef_search=160 | 100% | 100% | 100% | 100% |
| pgvector HNSW | ef_search=320 | 100% | 100% | 100% | 100% |
| pgvector HNSW | ef_search=640 | 100% | 100% | 100% | 100% |
| VectorChord | probes=10,epsilon=1.9 | 100% | 82% | 41% | 21% |
| VectorChord | probes=20,epsilon=1.9 | 100% | 86% | 43% | 22% |
| VectorChord | probes=40,epsilon=1.9 | 100% | 88% | 44% | 22% |
| VectorChord | probes=80,epsilon=1.9 | 100% | 89% | 44% | 22% |
| VectorChord | probes=160,epsilon=1.9 | 100% | 89% | 45% | 22% |
| VectorChord | probes=320,epsilon=1.9 | 100% | 90% | 45% | 22% |
| PRISM | nprobe=10 | 100% | 80% | 40% | 20% |
| PRISM | nprobe=20 | 100% | 89% | 44% | 22% |
| PRISM | nprobe=40 | 100% | 95% | 48% | 24% |
| PRISM | nprobe=80 | 100% | 100% | 50% | 25% |
| PRISM | nprobe=160 | 100% | 100% | 51% | 26% |
| pgvectorscale | list=50,rescore=25 | 100% | 100% | 85% | 42% |
| pgvectorscale | list=100,rescore=50 | 100% | 100% | 94% | 47% |
| pgvectorscale | list=100,rescore=100 | 100% | 100% | 100% | 55% |
| pgvectorscale | list=200,rescore=200 | 100% | 100% | 100% | 70% |
| pgvectorscale | list=400,rescore=400 | 100% | 100% | 100% | 93% |

## At recall 0.95 (interpolated between settings)

| engine | pages a query | misses, 0.25 GB | misses, 0.5 GB | misses, 1 GB | misses, 2 GB |
|---|---|---|---|---|---|
| proven | 867 | 125 | 52 | 49 | 49 |
| pgvector HNSW | 1,320 | 946 | 811 | 626 | 371 |
| VectorChord | 1,050 | 73 | 62 | 62 | 62 |
| PRISM | 612 | 102 | 48 | 48 | 48 |
| pgvectorscale | 3,511 | 1,832 | 669 | 42 | 42 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 10.00 | 4.14 | 3.92 | 3.92 |
| proven, all lists at once | 0.63 | 0.45 | 0.44 | 0.44 |
| pgvector HNSW, synchronous | 75.72 | 64.88 | 50.05 | 29.64 |
| VectorChord, synchronous | 5.87 | 4.95 | 4.95 | 4.95 |
| VectorChord, all lists at once | 0.50 | 0.47 | 0.47 | 0.47 |
| PRISM, synchronous | 8.16 | 3.84 | 3.84 | 3.84 |
| PRISM, all lists at once | 0.57 | 0.34 | 0.34 | 0.34 |
| pgvectorscale, synchronous | 146.60 | 53.53 | 3.38 | 3.38 |

I/O wait a query, ms, network block (EBS io2 class) (500 µs a read, 64,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 62.47 | 25.86 | 24.51 | 24.51 |
| proven, all lists at once | 3.95 | 2.80 | 2.75 | 2.75 |
| pgvector HNSW, synchronous | 473.24 | 405.48 | 312.81 | 185.26 |
| VectorChord, synchronous | 36.68 | 30.95 | 30.95 | 30.95 |
| VectorChord, all lists at once | 3.15 | 2.96 | 2.96 | 2.96 |
| PRISM, synchronous | 50.98 | 24.02 | 24.02 | 24.02 |
| PRISM, all lists at once | 3.56 | 2.14 | 2.14 | 2.14 |
| pgvectorscale, synchronous | 916.23 | 334.58 | 21.11 | 21.11 |

## At recall 0.97 (interpolated between settings)

| engine | pages a query | misses, 0.25 GB | misses, 0.5 GB | misses, 1 GB | misses, 2 GB |
|---|---|---|---|---|---|
| proven | 1,046 | 134 | 53 | 47 | 47 |
| pgvector HNSW | 2,018 | 1,464 | 1,239 | 936 | 535 |
| VectorChord | 1,500 | 72 | 61 | 61 | 61 |
| PRISM | 893 | 117 | 48 | 48 | 48 |
| pgvectorscale | 4,686 | 2,463 | 894 | 53 | 53 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 10.75 | 4.25 | 3.73 | 3.73 |
| proven, all lists at once | 0.66 | 0.45 | 0.43 | 0.43 |
| pgvector HNSW, synchronous | 117.16 | 99.14 | 74.88 | 42.78 |
| VectorChord, synchronous | 5.78 | 4.92 | 4.92 | 4.92 |
| VectorChord, all lists at once | 0.50 | 0.47 | 0.47 | 0.47 |
| PRISM, synchronous | 9.36 | 3.80 | 3.80 | 3.80 |
| PRISM, all lists at once | 0.61 | 0.32 | 0.32 | 0.32 |
| pgvectorscale, synchronous | 197.04 | 71.56 | 4.25 | 4.25 |

I/O wait a query, ms, network block (EBS io2 class) (500 µs a read, 64,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 67.16 | 26.57 | 23.34 | 23.34 |
| proven, all lists at once | 4.10 | 2.82 | 2.71 | 2.71 |
| pgvector HNSW, synchronous | 732.24 | 619.61 | 468.02 | 267.40 |
| VectorChord, synchronous | 36.10 | 30.74 | 30.74 | 30.74 |
| VectorChord, all lists at once | 3.13 | 2.96 | 2.96 | 2.96 |
| PRISM, synchronous | 58.47 | 23.76 | 23.76 | 23.76 |
| PRISM, all lists at once | 3.80 | 1.99 | 1.99 | 1.99 |
| pgvectorscale, synchronous | 1231.48 | 447.22 | 26.55 | 26.55 |

## At recall 0.99 (interpolated between settings)

| engine | pages a query | misses, 0.25 GB | misses, 0.5 GB | misses, 1 GB | misses, 2 GB |
|---|---|---|---|---|---|
| proven | 1,616 | 151 | 53 | 43 | 43 |
| pgvector HNSW | 4,898 | 3,602 | 2,992 | 2,173 | 1,126 |
| VectorChord | 3,608 | 72 | 61 | 61 | 61 |
| PRISM | 1,617 | 135 | 49 | 48 | 48 |
| pgvectorscale | 7,987 | 4,309 | 1,653 | 130 | 114 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 12.08 | 4.26 | 3.47 | 3.47 |
| proven, all lists at once | 0.70 | 0.45 | 0.43 | 0.43 |
| pgvector HNSW, synchronous | 288.16 | 239.35 | 173.85 | 90.10 |
| VectorChord, synchronous | 5.72 | 4.91 | 4.91 | 4.91 |
| VectorChord, all lists at once | 0.50 | 0.47 | 0.47 | 0.47 |
| PRISM, synchronous | 10.79 | 3.92 | 3.87 | 3.87 |
| PRISM, all lists at once | 0.65 | 0.31 | 0.30 | 0.30 |
| pgvectorscale, synchronous | 344.74 | 132.23 | 10.38 | 9.15 |

I/O wait a query, ms, network block (EBS io2 class) (500 µs a read, 64,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 75.48 | 26.61 | 21.69 | 21.69 |
| proven, all lists at once | 4.36 | 2.82 | 2.66 | 2.66 |
| pgvector HNSW, synchronous | 1801.03 | 1495.97 | 1086.55 | 563.14 |
| VectorChord, synchronous | 35.78 | 30.72 | 30.72 | 30.72 |
| VectorChord, all lists at once | 3.12 | 2.95 | 2.95 | 2.95 |
| PRISM, synchronous | 67.46 | 24.48 | 24.18 | 24.18 |
| PRISM, all lists at once | 4.07 | 1.92 | 1.85 | 1.85 |
| pgvectorscale, synchronous | 2154.62 | 826.42 | 64.90 | 57.20 |
