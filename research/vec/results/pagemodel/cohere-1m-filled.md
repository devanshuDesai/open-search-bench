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

## Misses a query, by cache size (second half of the queries; cache: the first half's most-read pages, the rest of the budget to the other pages, the most-read kind first)

| engine | setting | recall | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|---|---|
| proven | probes=64 | 0.9037 | 109 | 50 | 16 | 12 |
| proven | probes=128 | 0.9439 | 122 | 51 | 16 | 12 |
| proven | probes=256 | 0.9698 | 134 | 53 | 16 | 12 |
| proven | probes=512 | 0.9859 | 147 | 53 | 15 | 12 |
| proven | probes=1024 | 0.9948 | 156 | 53 | 15 | 12 |
| pgvector HNSW | ef_search=40 | 0.9384 | 732 | 634 | 495 | 294 |
| pgvector HNSW | ef_search=80 | 0.9668 | 1,257 | 1,068 | 814 | 475 |
| pgvector HNSW | ef_search=160 | 0.9827 | 2,290 | 1,921 | 1,419 | 774 |
| pgvector HNSW | ef_search=320 | 0.9936 | 4,249 | 3,520 | 2,545 | 1,300 |
| pgvector HNSW | ef_search=640 | 0.9968 | 7,873 | 6,487 | 4,615 | 2,272 |
| VectorChord | probes=10,epsilon=1.9 | 0.8199 | 82 | 66 | 59 | 46 |
| VectorChord | probes=20,epsilon=1.9 | 0.8882 | 78 | 63 | 56 | 44 |
| VectorChord | probes=40,epsilon=1.9 | 0.9350 | 74 | 62 | 56 | 44 |
| VectorChord | probes=80,epsilon=1.9 | 0.9684 | 72 | 61 | 55 | 43 |
| VectorChord | probes=160,epsilon=1.9 | 0.9867 | 72 | 61 | 55 | 43 |
| VectorChord | probes=320,epsilon=1.9 | 0.9943 | 71 | 61 | 55 | 43 |
| PRISM | nprobe=10 | 0.8549 | 80 | 36 | 31 | 22 |
| PRISM | nprobe=20 | 0.9118 | 83 | 39 | 34 | 23 |
| PRISM | nprobe=40 | 0.9542 | 104 | 41 | 36 | 25 |
| PRISM | nprobe=80 | 0.9803 | 125 | 47 | 38 | 26 |
| PRISM | nprobe=160 | 0.9948 | 140 | 50 | 41 | 28 |
| pgvectorscale | list=50,rescore=25 | 0.9379 | 1,451 | 533 | 32 | 23 |
| pgvectorscale | list=100,rescore=50 | 0.9711 | 2,498 | 907 | 52 | 38 |
| pgvectorscale | list=100,rescore=100 | 0.9865 | 3,249 | 1,240 | 95 | 66 |
| pgvectorscale | list=200,rescore=200 | 0.9947 | 5,733 | 2,207 | 177 | 119 |
| pgvectorscale | list=400,rescore=400 | 0.9981 | 10,002 | 3,922 | 333 | 211 |

Where the misses are: index / table / TOAST (TOAST index and TOAST table), a query.

| engine | setting | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|---|
| proven | probes=64 | 77 / 10 / 22 | 28 / 5 / 17 | 0 / 0 / 16 | 0 / 0 / 12 |
| proven | probes=128 | 87 / 11 / 24 | 30 / 5 / 17 | 0 / 0 / 16 | 0 / 0 / 12 |
| proven | probes=256 | 97 / 12 / 25 | 30 / 5 / 17 | 0 / 0 / 16 | 0 / 0 / 12 |
| proven | probes=512 | 110 / 12 / 25 | 30 / 6 / 18 | 0 / 0 / 15 | 0 / 0 / 12 |
| proven | probes=1024 | 118 / 13 / 25 | 29 / 6 / 18 | 0 / 0 / 15 | 0 / 0 / 12 |
| pgvector HNSW | ef_search=40 | 703 / 10 / 20 | 606 / 9 / 19 | 471 / 8 / 17 | 275 / 5 / 14 |
| pgvector HNSW | ef_search=80 | 1,227 / 10 / 20 | 1,038 / 10 / 20 | 786 / 9 / 19 | 452 / 6 / 16 |
| pgvector HNSW | ef_search=160 | 2,260 / 10 / 20 | 1,891 / 10 / 20 | 1,390 / 10 / 20 | 747 / 9 / 18 |
| pgvector HNSW | ef_search=320 | 4,219 / 10 / 20 | 3,490 / 10 / 20 | 2,515 / 10 / 20 | 1,270 / 10 / 20 |
| pgvector HNSW | ef_search=640 | 7,843 / 10 / 20 | 6,457 / 10 / 20 | 4,585 / 10 / 20 | 2,242 / 10 / 20 |
| VectorChord | probes=10,epsilon=1.9 | 59 / 7 / 16 | 47 / 5 / 14 | 41 / 5 / 14 | 28 / 5 / 14 |
| VectorChord | probes=20,epsilon=1.9 | 54 / 7 / 17 | 44 / 5 / 14 | 38 / 5 / 14 | 26 / 5 / 14 |
| VectorChord | probes=40,epsilon=1.9 | 50 / 7 / 17 | 43 / 5 / 14 | 37 / 5 / 14 | 25 / 5 / 14 |
| VectorChord | probes=80,epsilon=1.9 | 48 / 7 / 17 | 42 / 5 / 14 | 37 / 5 / 14 | 25 / 5 / 14 |
| VectorChord | probes=160,epsilon=1.9 | 47 / 7 / 17 | 42 / 5 / 14 | 36 / 5 / 14 | 25 / 5 / 14 |
| VectorChord | probes=320,epsilon=1.9 | 47 / 8 / 17 | 42 / 5 / 14 | 36 / 5 / 14 | 25 / 5 / 14 |
| PRISM | nprobe=10 | 33 / 6 / 41 | 0 / 0 / 36 | 0 / 0 / 31 | 0 / 0 / 22 |
| PRISM | nprobe=20 | 31 / 6 / 46 | 0 / 0 / 39 | 0 / 0 / 34 | 0 / 0 / 23 |
| PRISM | nprobe=40 | 35 / 13 / 56 | 0 / 0 / 41 | 0 / 0 / 36 | 0 / 0 / 25 |
| PRISM | nprobe=80 | 33 / 24 / 69 | 1 / 1 / 44 | 0 / 0 / 38 | 0 / 0 / 26 |
| PRISM | nprobe=160 | 22 / 35 / 83 | 1 / 1 / 48 | 0 / 0 / 41 | 0 / 0 / 28 |
| pgvectorscale | list=50,rescore=25 | 1,349 / 34 / 68 | 431 / 34 / 68 | 0 / 0 / 32 | 0 / 0 / 23 |
| pgvectorscale | list=100,rescore=50 | 2,321 / 59 / 118 | 730 / 59 / 118 | 0 / 0 / 52 | 0 / 0 / 38 |
| pgvectorscale | list=100,rescore=100 | 2,924 / 108 / 217 | 915 / 108 / 217 | 0 / 0 / 94 | 0 / 0 / 66 |
| pgvectorscale | list=200,rescore=200 | 5,113 / 206 / 414 | 1,587 / 206 / 414 | 0 / 0 / 177 | 0 / 0 / 119 |
| pgvectorscale | list=400,rescore=400 | 8,803 / 396 / 803 | 2,723 / 396 / 803 | 0 / 0 / 333 | 0 / 0 / 211 |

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
| proven | 867 | 125 | 52 | 16 | 12 |
| pgvector HNSW | 1,320 | 946 | 811 | 626 | 368 |
| VectorChord | 1,050 | 73 | 61 | 55 | 43 |
| PRISM | 612 | 102 | 41 | 36 | 25 |
| pgvectorscale | 3,511 | 1,832 | 669 | 39 | 29 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 10.00 | 4.14 | 1.24 | 0.98 |
| proven, all lists at once | 0.63 | 0.45 | 0.20 | 0.19 |
| pgvector HNSW, synchronous | 75.72 | 64.88 | 50.05 | 29.41 |
| VectorChord, synchronous | 5.87 | 4.90 | 4.42 | 3.47 |
| VectorChord, all lists at once | 0.50 | 0.47 | 0.46 | 0.43 |
| PRISM, synchronous | 8.16 | 3.29 | 2.85 | 1.96 |
| PRISM, all lists at once | 0.57 | 0.23 | 0.21 | 0.19 |
| pgvectorscale, synchronous | 146.60 | 53.53 | 3.15 | 2.29 |

I/O wait a query, ms, network block (EBS io2 class) (500 µs a read, 64,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 62.47 | 25.86 | 7.78 | 6.11 |
| proven, all lists at once | 3.95 | 2.80 | 1.24 | 1.19 |
| pgvector HNSW, synchronous | 473.24 | 405.48 | 312.81 | 183.80 |
| VectorChord, synchronous | 36.68 | 30.60 | 27.64 | 21.70 |
| VectorChord, all lists at once | 3.15 | 2.95 | 2.86 | 2.67 |
| PRISM, synchronous | 50.98 | 20.59 | 17.82 | 12.27 |
| PRISM, all lists at once | 3.56 | 1.43 | 1.34 | 1.17 |
| pgvectorscale, synchronous | 916.23 | 334.58 | 19.70 | 14.28 |

## At recall 0.97 (interpolated between settings)

| engine | pages a query | misses, 0.25 GB | misses, 0.5 GB | misses, 1 GB | misses, 2 GB |
|---|---|---|---|---|---|
| proven | 1,046 | 134 | 53 | 16 | 12 |
| pgvector HNSW | 2,018 | 1,464 | 1,239 | 936 | 535 |
| VectorChord | 1,500 | 72 | 61 | 55 | 43 |
| PRISM | 893 | 117 | 45 | 37 | 26 |
| pgvectorscale | 4,686 | 2,463 | 894 | 52 | 37 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 10.75 | 4.25 | 1.24 | 0.98 |
| proven, all lists at once | 0.66 | 0.45 | 0.20 | 0.19 |
| pgvector HNSW, synchronous | 117.16 | 99.14 | 74.88 | 42.78 |
| VectorChord, synchronous | 5.78 | 4.87 | 4.40 | 3.45 |
| VectorChord, all lists at once | 0.50 | 0.47 | 0.46 | 0.43 |
| PRISM, synchronous | 9.36 | 3.58 | 2.99 | 2.06 |
| PRISM, all lists at once | 0.61 | 0.27 | 0.21 | 0.18 |
| pgvectorscale, synchronous | 197.04 | 71.56 | 4.13 | 2.97 |

I/O wait a query, ms, network block (EBS io2 class) (500 µs a read, 64,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 67.16 | 26.57 | 7.77 | 6.10 |
| proven, all lists at once | 4.10 | 2.82 | 1.24 | 1.19 |
| pgvector HNSW, synchronous | 732.24 | 619.61 | 468.02 | 267.40 |
| VectorChord, synchronous | 36.10 | 30.42 | 27.48 | 21.59 |
| VectorChord, all lists at once | 3.13 | 2.95 | 2.85 | 2.67 |
| PRISM, synchronous | 58.47 | 22.36 | 18.71 | 12.86 |
| PRISM, all lists at once | 3.80 | 1.70 | 1.32 | 1.14 |
| pgvectorscale, synchronous | 1231.48 | 447.22 | 25.79 | 18.55 |

## At recall 0.99 (interpolated between settings)

| engine | pages a query | misses, 0.25 GB | misses, 0.5 GB | misses, 1 GB | misses, 2 GB |
|---|---|---|---|---|---|
| proven | 1,616 | 151 | 53 | 15 | 12 |
| pgvector HNSW | 4,898 | 3,602 | 2,992 | 2,173 | 1,126 |
| VectorChord | 3,608 | 72 | 61 | 55 | 43 |
| PRISM | 1,617 | 135 | 49 | 40 | 27 |
| pgvectorscale | 7,987 | 4,309 | 1,653 | 130 | 89 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 12.08 | 4.26 | 1.24 | 0.97 |
| proven, all lists at once | 0.70 | 0.45 | 0.20 | 0.19 |
| pgvector HNSW, synchronous | 288.16 | 239.35 | 173.85 | 90.10 |
| VectorChord, synchronous | 5.72 | 4.87 | 4.40 | 3.46 |
| VectorChord, all lists at once | 0.50 | 0.47 | 0.46 | 0.43 |
| PRISM, synchronous | 10.79 | 3.90 | 3.20 | 2.19 |
| PRISM, all lists at once | 0.65 | 0.31 | 0.21 | 0.18 |
| pgvectorscale, synchronous | 344.74 | 132.23 | 10.38 | 7.10 |

I/O wait a query, ms, network block (EBS io2 class) (500 µs a read, 64,000 reads/s):

| engine | 0.25 GB | 0.5 GB | 1 GB | 2 GB |
|---|---|---|---|---|
| proven, synchronous | 75.48 | 26.61 | 7.72 | 6.06 |
| proven, all lists at once | 4.36 | 2.82 | 1.24 | 1.19 |
| pgvector HNSW, synchronous | 1801.03 | 1495.97 | 1086.55 | 563.14 |
| VectorChord, synchronous | 35.78 | 30.41 | 27.48 | 21.61 |
| VectorChord, all lists at once | 3.12 | 2.95 | 2.85 | 2.67 |
| PRISM, synchronous | 67.46 | 24.39 | 19.99 | 13.69 |
| PRISM, all lists at once | 4.07 | 1.91 | 1.30 | 1.11 |
| pgvectorscale, synchronous | 2154.62 | 826.42 | 64.90 | 44.39 |
