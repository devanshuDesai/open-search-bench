## Pages a query reads (cohere-1m; recall on the second half of the queries, which the cache model counts)

| engine | setting | queries | recall | pages a query | index | table | TOAST | distinct pages read (MiB) |
|---|---|---|---|---|---|---|---|---|
| proven | probes=64 | 1000 | 0.9004 | 658 | 608 | 13 | 37 | 637 |
| proven | probes=128 | 1000 | 0.9432 | 822 | 772 | 13 | 37 | 658 |
| proven | probes=256 | 1000 | 0.9704 | 1,058 | 1,008 | 13 | 37 | 671 |
| proven | probes=512 | 1000 | 0.9862 | 1,406 | 1,356 | 13 | 36 | 679 |
| proven | probes=1024 | 1000 | 0.9952 | 1,914 | 1,864 | 13 | 36 | 682 |
| pgvector HNSW | ef_search=40 | 1000 | 0.9310 | 1,039 | 1,000 | 10 | 29 | 2,851 |
| pgvector HNSW | ef_search=80 | 1000 | 0.9626 | 1,747 | 1,708 | 10 | 29 | 3,417 |
| pgvector HNSW | ef_search=160 | 1000 | 0.9788 | 3,148 | 3,110 | 10 | 29 | 3,816 |
| pgvector HNSW | ef_search=320 | 1000 | 0.9906 | 5,794 | 5,755 | 10 | 29 | 3,993 |
| pgvector HNSW | ef_search=640 | 1000 | 0.9954 | 10,637 | 10,598 | 10 | 29 | 4,045 |
| VectorChord | probes=10,epsilon=1.9 | 1000 | 0.8244 | 289 | 251 | 10 | 29 | 647 |
| VectorChord | probes=20,epsilon=1.9 | 1000 | 0.8908 | 453 | 414 | 10 | 29 | 662 |
| VectorChord | probes=40,epsilon=1.9 | 1000 | 0.9358 | 773 | 735 | 10 | 29 | 669 |
| VectorChord | probes=80,epsilon=1.9 | 1000 | 0.9684 | 1,401 | 1,362 | 10 | 29 | 675 |
| VectorChord | probes=160,epsilon=1.9 | 1000 | 0.9872 | 2,613 | 2,574 | 10 | 29 | 679 |
| VectorChord | probes=320,epsilon=1.9 | 1000 | 0.9954 | 4,923 | 4,885 | 10 | 29 | 681 |
| PRISM | nprobe=10 | 1000 | 0.8476 | 260 | 127 | 39 | 95 | 576 |
| PRISM | nprobe=20 | 1000 | 0.9100 | 397 | 251 | 43 | 103 | 619 |
| PRISM | nprobe=40 | 1000 | 0.9506 | 638 | 480 | 46 | 111 | 650 |
| PRISM | nprobe=80 | 1000 | 0.9798 | 1,061 | 892 | 50 | 119 | 677 |
| PRISM | nprobe=160 | 1000 | 0.9948 | 1,895 | 1,714 | 54 | 127 | 701 |
| pgvectorscale | list=50,rescore=25 | 1000 | 0.9366 | 2,825 | 2,706 | 34 | 85 | 993 |
| pgvectorscale | list=100,rescore=50 | 1000 | 0.9712 | 4,782 | 4,586 | 59 | 137 | 1,160 |
| pgvectorscale | list=100,rescore=100 | 1000 | 0.9848 | 6,106 | 5,761 | 108 | 237 | 1,454 |
| pgvectorscale | list=200,rescore=200 | 1000 | 0.9946 | 10,630 | 9,990 | 206 | 434 | 1,930 |
| pgvectorscale | list=400,rescore=400 | 1000 | 0.9974 | 18,219 | 17,000 | 396 | 823 | 2,604 |

How full the frozen cache is from the training half alone (below 100%, frozen and lru leave the rest empty):

| engine | setting | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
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

## Misses a query, by setting (frozen, uniform, ranked, lru)

| engine | setting | recall | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|---|
| proven | probes=64 | 0.9004 | 109 / 109 / 109 / 137 | 53 / 53 / 50 / 49 | 53 / 46 / 12 / 38 | 53 / 33 / 8 / 38 |
| proven | probes=128 | 0.9432 | 122 / 122 / 122 / 163 | 51 / 51 / 51 / 51 | 50 / 44 / 12 / 36 | 50 / 31 / 8 / 36 |
| proven | probes=256 | 0.9704 | 134 / 134 / 134 / 184 | 53 / 53 / 53 / 54 | 47 / 41 / 12 / 34 | 47 / 29 / 8 / 34 |
| proven | probes=512 | 0.9862 | 147 / 147 / 147 / 209 | 53 / 53 / 53 / 54 | 44 / 39 / 12 / 32 | 44 / 28 / 8 / 32 |
| proven | probes=1024 | 0.9952 | 156 / 156 / 156 / 234 | 53 / 53 / 53 / 54 | 43 / 38 / 12 / 31 | 43 / 27 / 8 / 31 |
| pgvector HNSW | ef_search=40 | 0.9310 | 732 / 732 / 732 / 829 | 634 / 634 / 634 / 719 | 495 / 495 / 495 / 543 | 299 / 297 / 292 / 295 |
| pgvector HNSW | ef_search=80 | 0.9626 | 1,257 / 1,257 / 1,257 / 1,455 | 1,068 / 1,068 / 1,068 / 1,259 | 814 / 814 / 814 / 950 | 475 / 475 / 475 / 500 |
| pgvector HNSW | ef_search=160 | 0.9788 | 2,290 / 2,290 / 2,290 / 2,690 | 1,921 / 1,921 / 1,921 / 2,323 | 1,419 / 1,419 / 1,419 / 1,753 | 774 / 774 / 774 / 908 |
| pgvector HNSW | ef_search=320 | 0.9906 | 4,249 / 4,249 / 4,249 / 5,062 | 3,520 / 3,520 / 3,520 / 4,378 | 2,545 / 2,545 / 2,545 / 3,256 | 1,300 / 1,300 / 1,300 / 1,684 |
| pgvector HNSW | ef_search=640 | 0.9954 | 7,873 / 7,873 / 7,873 / 9,434 | 6,487 / 6,487 / 6,487 / 8,261 | 4,615 / 4,615 / 4,615 / 6,153 | 2,272 / 2,272 / 2,272 / 3,102 |
| VectorChord | probes=10,epsilon=1.9 | 0.8244 | 82 / 82 / 82 / 95 | 67 / 66 / 58 / 60 | 67 / 62 / 51 / 58 | 67 / 53 / 38 / 58 |
| VectorChord | probes=20,epsilon=1.9 | 0.8908 | 78 / 78 / 78 / 95 | 63 / 63 / 55 / 59 | 63 / 59 / 48 / 57 | 63 / 50 / 36 / 57 |
| VectorChord | probes=40,epsilon=1.9 | 0.9358 | 74 / 74 / 74 / 92 | 62 / 62 / 53 / 59 | 62 / 58 / 47 / 56 | 62 / 49 / 35 / 56 |
| VectorChord | probes=80,epsilon=1.9 | 0.9684 | 72 / 72 / 72 / 86 | 61 / 61 / 57 / 59 | 61 / 57 / 51 / 56 | 61 / 49 / 39 / 56 |
| VectorChord | probes=160,epsilon=1.9 | 0.9872 | 72 / 72 / 72 / 80 | 61 / 61 / 61 / 59 | 61 / 57 / 55 / 56 | 61 / 49 / 43 / 56 |
| VectorChord | probes=320,epsilon=1.9 | 0.9954 | 71 / 71 / 71 / 75 | 61 / 61 / 61 / 59 | 61 / 57 / 55 / 57 | 61 / 49 / 43 / 57 |
| PRISM | nprobe=10 | 0.8476 | 80 / 80 / 80 / 93 | 54 / 52 / 35 / 44 | 54 / 45 / 30 / 43 | 54 / 31 / 20 / 43 |
| PRISM | nprobe=20 | 0.9100 | 83 / 83 / 83 / 123 | 51 / 50 / 38 / 44 | 51 / 43 / 33 / 42 | 51 / 30 / 22 / 42 |
| PRISM | nprobe=40 | 0.9506 | 104 / 104 / 104 / 159 | 48 / 47 / 41 / 45 | 48 / 41 / 35 / 41 | 48 / 28 / 24 / 41 |
| PRISM | nprobe=80 | 0.9798 | 125 / 125 / 125 / 200 | 47 / 47 / 47 / 47 | 47 / 41 / 38 / 43 | 47 / 28 / 26 / 43 |
| PRISM | nprobe=160 | 0.9948 | 140 / 140 / 140 / 232 | 50 / 50 / 50 / 50 | 49 / 42 / 40 / 45 | 49 / 29 / 28 / 45 |
| pgvectorscale | list=50,rescore=25 | 0.9366 | 1,451 / 1,451 / 1,451 / 1,683 | 533 / 533 / 533 / 714 | 36 / 34 / 31 / 32 | 36 / 25 / 22 / 32 |
| pgvectorscale | list=100,rescore=50 | 0.9712 | 2,498 / 2,498 / 2,498 / 2,950 | 907 / 907 / 907 / 1,249 | 54 / 53 / 52 / 52 | 54 / 38 / 37 / 51 |
| pgvectorscale | list=100,rescore=100 | 0.9848 | 3,249 / 3,249 / 3,249 / 3,901 | 1,240 / 1,240 / 1,240 / 1,765 | 95 / 95 / 95 / 95 | 90 / 66 / 66 / 83 |
| pgvectorscale | list=200,rescore=200 | 0.9946 | 5,733 / 5,733 / 5,733 / 7,079 | 2,207 / 2,207 / 2,207 / 3,250 | 177 / 177 / 177 / 182 | 147 / 119 / 119 / 130 |
| pgvectorscale | list=400,rescore=400 | 0.9974 | 10,002 / 10,002 / 10,002 / 13,136 | 3,922 / 3,922 / 3,922 / 6,059 | 333 / 333 / 333 / 357 | 224 / 211 / 211 / 210 |

Where the misses are (ranked cache): index / table / TOAST (TOAST index and TOAST table), a query.

| engine | setting | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | probes=64 | 77 / 10 / 22 | 28 / 5 / 17 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=128 | 87 / 11 / 24 | 30 / 5 / 17 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=256 | 97 / 12 / 25 | 30 / 5 / 17 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=512 | 110 / 12 / 25 | 30 / 6 / 18 | 0 / 0 / 12 | 0 / 0 / 8 |
| proven | probes=1024 | 118 / 13 / 25 | 29 / 6 / 18 | 0 / 0 / 12 | 0 / 0 / 8 |
| pgvector HNSW | ef_search=40 | 703 / 10 / 20 | 606 / 9 / 19 | 471 / 8 / 17 | 278 / 5 / 10 |
| pgvector HNSW | ef_search=80 | 1,227 / 10 / 20 | 1,038 / 10 / 20 | 786 / 9 / 19 | 452 / 6 / 16 |
| pgvector HNSW | ef_search=160 | 2,260 / 10 / 20 | 1,891 / 10 / 20 | 1,390 / 10 / 20 | 747 / 9 / 18 |
| pgvector HNSW | ef_search=320 | 4,219 / 10 / 20 | 3,490 / 10 / 20 | 2,515 / 10 / 20 | 1,270 / 10 / 20 |
| pgvector HNSW | ef_search=640 | 7,843 / 10 / 20 | 6,457 / 10 / 20 | 4,585 / 10 / 20 | 2,242 / 10 / 20 |
| VectorChord | probes=10,epsilon=1.9 | 59 / 7 / 16 | 48 / 0 / 10 | 41 / 0 / 10 | 28 / 0 / 10 |
| VectorChord | probes=20,epsilon=1.9 | 54 / 7 / 17 | 45 / 0 / 10 | 39 / 0 / 10 | 26 / 0 / 10 |
| VectorChord | probes=40,epsilon=1.9 | 50 / 7 / 17 | 44 / 0 / 10 | 38 / 0 / 10 | 26 / 0 / 10 |
| VectorChord | probes=80,epsilon=1.9 | 48 / 7 / 17 | 43 / 5 / 10 | 37 / 5 / 10 | 25 / 5 / 10 |
| VectorChord | probes=160,epsilon=1.9 | 47 / 7 / 17 | 42 / 5 / 14 | 36 / 5 / 14 | 25 / 5 / 14 |
| VectorChord | probes=320,epsilon=1.9 | 47 / 8 / 17 | 42 / 5 / 14 | 36 / 5 / 14 | 25 / 5 / 14 |
| PRISM | nprobe=10 | 33 / 6 / 41 | 0 / 0 / 35 | 0 / 0 / 30 | 0 / 0 / 20 |
| PRISM | nprobe=20 | 31 / 6 / 46 | 0 / 0 / 38 | 0 / 0 / 33 | 0 / 0 / 22 |
| PRISM | nprobe=40 | 35 / 13 / 56 | 0 / 0 / 41 | 0 / 0 / 35 | 0 / 0 / 24 |
| PRISM | nprobe=80 | 33 / 24 / 69 | 1 / 1 / 44 | 0 / 0 / 38 | 0 / 0 / 26 |
| PRISM | nprobe=160 | 22 / 35 / 83 | 1 / 1 / 48 | 0 / 0 / 40 | 0 / 0 / 28 |
| pgvectorscale | list=50,rescore=25 | 1,349 / 34 / 68 | 431 / 34 / 68 | 0 / 0 / 31 | 0 / 0 / 22 |
| pgvectorscale | list=100,rescore=50 | 2,321 / 59 / 118 | 730 / 59 / 118 | 0 / 0 / 52 | 0 / 0 / 37 |
| pgvectorscale | list=100,rescore=100 | 2,924 / 108 / 217 | 915 / 108 / 217 | 0 / 0 / 94 | 0 / 0 / 66 |
| pgvectorscale | list=200,rescore=200 | 5,113 / 206 / 414 | 1,587 / 206 / 414 | 0 / 0 / 177 | 0 / 0 / 119 |
| pgvectorscale | list=400,rescore=400 | 8,803 / 396 / 803 | 2,723 / 396 / 803 | 0 / 0 / 333 | 0 / 0 / 211 |

## At recall 0.95 (interpolated between settings)

Misses a query, frozen / uniform / ranked / lru:

| engine | pages a query | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | 881 | 125 / 125 / 125 / 168 | 52 / 52 / 52 / 52 | 49 / 43 / 12 / 35 | 49 / 31 / 8 / 35 |
| pgvector HNSW | 1,464 | 1,048 / 1,048 / 1,048 / 1,205 | 895 / 895 / 895 / 1,044 | 687 / 687 / 687 / 788 | 404 / 404 / 402 / 418 |
| VectorChord | 1,047 | 73 / 73 / 73 / 89 | 62 / 61 / 55 / 59 | 62 / 57 / 49 / 56 | 62 / 49 / 37 / 56 |
| PRISM | 634 | 104 / 104 / 104 / 159 | 48 / 47 / 41 / 45 | 48 / 41 / 35 / 41 | 48 / 28 / 24 / 41 |
| pgvectorscale | 3,583 | 1,856 / 1,856 / 1,856 / 2,174 | 678 / 678 / 678 / 921 | 43 / 41 / 39 / 40 | 43 / 30 / 28 / 39 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s), lru cache: serial (upper bound) / steps (list indexes, lower bound):

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 13.43 / 0.74 | 4.16 / 0.45 | 2.80 / 0.39 | 2.80 / 0.39 |
| pgvector HNSW | 96.41 | 83.52 | 63.04 | 33.45 |
| VectorChord | 7.14 / 0.54 | 4.72 / 0.47 | 4.50 / 0.45 | 4.50 / 0.45 |
| PRISM | 12.70 / 0.72 | 3.62 / 0.30 | 3.30 / 0.24 | 3.30 / 0.24 |
| pgvectorscale | 173.92 | 73.67 | 3.20 | 3.15 |

## At recall 0.97 (interpolated between settings)

Misses a query, frozen / uniform / ranked / lru:

| engine | pages a query | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | 1,055 | 134 / 134 / 134 / 183 | 53 / 53 / 53 / 54 | 47 / 41 / 12 / 34 | 47 / 29 / 8 / 34 |
| pgvector HNSW | 2,387 | 1,728 / 1,728 / 1,728 / 2,019 | 1,457 / 1,457 / 1,457 / 1,745 | 1,091 / 1,091 / 1,091 / 1,317 | 611 / 611 / 611 / 686 |
| VectorChord | 1,504 | 72 / 72 / 72 / 85 | 61 / 61 / 57 / 59 | 61 / 57 / 51 / 56 | 61 / 49 / 40 / 56 |
| PRISM | 919 | 118 / 118 / 118 / 186 | 48 / 47 / 45 / 47 | 48 / 41 / 37 / 42 | 48 / 28 / 25 / 42 |
| pgvectorscale | 4,714 | 2,461 / 2,461 / 2,461 / 2,906 | 894 / 894 / 894 / 1,230 | 53 / 52 / 51 / 51 | 53 / 37 / 37 / 50 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s), lru cache: serial (upper bound) / steps (list indexes, lower bound):

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 14.68 / 0.78 | 4.28 / 0.45 | 2.68 / 0.38 | 2.68 / 0.38 |
| pgvector HNSW | 161.52 | 139.64 | 105.34 | 54.91 |
| VectorChord | 6.83 / 0.53 | 4.73 / 0.47 | 4.51 / 0.45 | 4.51 / 0.45 |
| PRISM | 14.92 / 0.79 | 3.73 / 0.30 | 3.38 / 0.23 | 3.38 / 0.23 |
| pgvectorscale | 232.52 | 98.40 | 4.11 | 4.01 |

## At recall 0.99 (interpolated between settings)

Misses a query, frozen / uniform / ranked / lru:

| engine | pages a query | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|---|
| proven | 1,620 | 151 / 151 / 151 / 220 | 53 / 53 / 53 / 54 | 43 / 38 / 12 / 32 | 43 / 27 / 8 / 32 |
| pgvector HNSW | 5,659 | 4,150 / 4,150 / 4,150 / 4,942 | 3,439 / 3,439 / 3,439 / 4,274 | 2,488 / 2,488 / 2,488 / 3,179 | 1,273 / 1,273 / 1,273 / 1,645 |
| VectorChord | 3,402 | 72 / 72 / 72 / 78 | 61 / 61 / 61 / 59 | 61 / 57 / 55 / 57 | 61 / 49 / 43 / 57 |
| PRISM | 1,628 | 135 / 135 / 135 / 222 | 49 / 49 / 49 / 49 | 48 / 42 / 40 / 44 | 48 / 29 / 27 / 44 |
| pgvectorscale | 8,506 | 4,567 / 4,567 / 4,567 / 5,587 | 1,753 / 1,753 / 1,753 / 2,553 | 138 / 138 / 138 / 142 | 120 / 94 / 94 / 108 |

I/O wait a query, ms, local NVMe (80 µs a read, 400,000 reads/s), lru cache: serial (upper bound) / steps (list indexes, lower bound):

| engine | 0.25 GiB | 0.5 GiB | 1 GiB | 2 GiB |
|---|---|---|---|---|
| proven | 17.56 / 0.87 | 4.34 / 0.45 | 2.54 / 0.38 | 2.54 / 0.38 |
| pgvector HNSW | 395.33 | 341.88 | 254.34 | 131.56 |
| VectorChord | 6.25 / 0.52 | 4.75 / 0.47 | 4.52 / 0.45 | 4.52 / 0.45 |
| PRISM | 17.77 / 0.88 | 3.93 / 0.31 | 3.52 / 0.22 | 3.52 / 0.22 |
| pgvectorscale | 446.99 | 204.24 | 11.33 | 8.62 |
