# Posting-list compression and index layout for the bitbm25 kernel

Research notes, 2026-11-20. Scope: where the bytes of the current index go, what the literature and the
competing engines achieve per posting, and which compact encodings keep the 64-row-block algebra
(bitmap AND / OR / popcount, per-block score bounds) and exact BM25.

Confidence tags: **[V]** verified (I read the primary source or the local file, or I computed it here
from files that already existed), **[L]** likely (secondary source, or derived by algebra/inference
from verified inputs), **[U]** unverified (my estimate or model output; needs the experiment).

What I ran locally (no builds, no benchmarks, nothing written outside this file): read-only queries
against the benchmark's existing oracle DuckDB files (`df`, `dl`, `postings` tables), `ls` of the
existing Tantivy index files, and throwaway "size-only" Python that computes how many bits an
encoding *would* use on real postings without implementing a decoder. Method details in the appendix.
Sibling notes cover adjacent areas and I do not repeat them: `reordering.md` (docid assignment),
`positions.md` (phrases), `dictionary.md` (lexicon structure), `pruning.md` (top-k algorithms),
`tin.md` (TIN teardown).

---

## 1. Summary

1. **Where the bytes go (Wikipedia 4.64M docs, 586.08M postings, current layout 3.269 GB).**
   Solving the recorded index sizes of three successive layouts gives 209.8M singles (36% of
   postings), 83.4M multis holding 376.3M rows (4.51 rows per multi), 293.2M block entries. Bytes:
   singles 38.5%, multi fixed part (17 B each) 43.4%, multi tf bytes 11.5%, lexicon 4.9%, dl + ids
   1.7%. That is **41.7 bits per posting** for docid + tf + bound. [L, exact algebra, section 2.2]
2. **What others pay on the same corpora (measured from the files on this machine).** Tantivy: 14.51
   bits/posting for docids + tf + skip/block-max data and 11.13 bits per position on Wikipedia; 13.06
   and 7.10 on MS MARCO 5M; 11.81 and 9.44 on cooking.stackexchange. Positions are 61% of Tantivy's
   Wikipedia index. [V]
3. **The floor.** Under an order-agnostic (Bernoulli) model with the real df and tf distributions the
   entropy is 7.62 (docids) + 1.67 (tf) = 9.29 bits/posting on Wikipedia and 7.81 + 1.16 = 8.97 on
   MS MARCO. Nobody gets under about 9 bits without reordering rows. So a non-positional index can be
   3.3x to 4x smaller than ours today, and about 0.7x to 0.95x of Tantivy's, not 0.3x. [V computation]
4. **A concrete design gets within 2 bits of the floor and keeps the block algebra**: dense terms
   (in at least 10% of rows) as raw 64-bit block masks indexed by block number; all other terms as
   Elias-Fano (or bit-packed) chunks of 128 row ids that are grouped into (block, mask) pairs while
   decoding; terms that occur once stored inline in the lexicon; tf as one flag bit plus a nibble for
   tf > 1. Exact size-only results on real postings: 9.08 bits/posting (cooking.SE 92K docs), 10.64
   (MS MARCO 150K), 10.88 (Wikipedia 50K) versus 36.3 / 40.7 / 42.8 in the current layout; the model
   at full Wikipedia scale says 11.2. [V on samples, U at full scale]
5. **The score-bound byte is the item that decides whether we end up smaller than Tantivy.** Kept at
   8 bits per block entry it costs 4.35 bits/posting and the compressed index lands at 15.6
   bits/posting, above Tantivy's 14.5. Options: 4 bits per entry (+2.2), 2 bits for single-row
   entries and 4 for multi-row ones (+1.0 to +1.4), or derive it (0). [U model, V entry counts on samples]
6. **Bounds can be derived instead of stored if blocks are length-homogeneous.** Measured on real
   postings: the bound f(largest tf in the entry, shortest length in the 64-row block) is on average
   3.09x (Wikipedia), 1.33x (MS MARCO), 1.83x (cooking.SE) above the exact bound in corpus order,
   which is the failure already recorded in commit 7d4f0cb. Partition rows into about 45 length
   classes (quarter-octave, host order kept inside each class) and the same formula is 1.045x /
   1.026x / 1.032x on average, with zero stored bytes and no k1, b or avgdl baked in. [V]
7. **Row order interacts with the codec.** Length ordering cuts LogGap by 13% on the Wikipedia sample
   but uniform Elias-Fano chunks only realise 6% of it; MS MARCO's corpus order is already clustered
   (LogGap 4.51 versus 5.70 when shuffled) and uniform Elias-Fano realises none of that (8.65 versus
   8.66). A partition-adaptive codec is needed to cash in any reordering. [V]
8. **Cheap certain wins**: lexicon 40.5 to about 8 bytes per term (front coding measured at 4.18
   bytes per term on the real vocabulary, 54% of terms occur once and can be inline); exact lengths
   32 to 10.8-11.9 bits per row; ids 64 to roughly 12-16 bits per row. At 150M docs these three are
   worth about 2.5 GB. [V measurements, U at 150M]
9. **Positions will dominate whatever we do.** A (dl, tf)-parameterised Elias-Fano code needs 9.11
   bits per position on Wikipedia and 6.63 on MS MARCO (Tantivy: 11.13 and 7.10); the combinatorial
   floor is 7.90 and 5.52. With positions the Wikipedia index would be about 2.3-2.5 GB against
   Tantivy 3.05 GB and ParadeDB 5.36 GB. [V computation, U for the final format]
10. **Correction to the brief**: "2.2 GB on MS MARCO" is the Phase-1 layout measured on 16 Nov. The
    compressed layout measured 1026.0 MiB on 17 Nov; the current layout (bound bytes and ids added
    since) should be about 1.13 GiB. It has not been re-measured. [V for the log entries, L for the estimate]

---

## 2. Findings: our index today

### 2.1 Layout facts from the source [V]

`/Volumes/ExternalData/repos/bitbm25/src/lib.rs` (commit 39367f4), struct `Index` and `sections()`:

| array | type | per | bytes |
|---|---|---|---|
| `lex_bytes` | u8 | term | term length (8.52 avg on Wikipedia) |
| `lex_off`, `s_start`, `m_start`, `mt_start` | usize each | term | 32 |
| `s_rows`, `s_tfs`, `s_ub` | u32, u8, u8 | single | 6 |
| `m_blocks`, `m_masks`, `m_tf_off`, `m_ub` | u32, u64, u32, u8 | multi | 17 |
| `m_tfs` | u8 | row of a multi | 1 |
| `big_keys`, `big_tfs` | u64, u32 | tf >= 255 | 12 (0.0077% of postings) |
| `dl`, `ids` | u32, u64 | row | 12 |

A multi with k rows costs 17 + k bytes; k singles would cost 6k. Break-even is k = 3.4, so every
2-row multi (19 B versus 12 B) and 3-row multi (20 B versus 18 B) is a loss; under the binomial
model 50% of multis have 2 rows and 19% have 3 (section 2.4).

Access pattern facts that matter for layout: the OR walk (`add_term_blocks`) reads `s_rows` + `s_ub`
(5 B per single) and `m_blocks` + `m_masks` + `m_ub` (13 B per multi), i.e. 7.3 B per entry on
Wikipedia = 29 bits per posting of memory traffic; `seek` is two binary searches from scratch per
(term, visited block); scoring reads `dl` for the block's rows, which are contiguous (256 B per
block), so we do not have ParadeDB's scattered-fieldnorm problem (section 3.8).

### 2.2 Solving the composition from recorded sizes [L]

The repository's result files record the index size of three successive layouts on the same corpus
(`/Volumes/ExternalData/repos/open-search-bench/results/2026111{7-151506,7-155612,9-151042}-paradedb-wikipedia.jsonl`),
and the git history gives each layout (`git show fe7e5f8:src/lib.rs`, `7d4f0cb`, HEAD):

- v3 (17 Nov 15:15): single 5 B, multi 18 B + k, `dl` 4 B + `dl_codes` 1 B per row: 3,109,995,791 B
- v4 (17 Nov 15:56): single 6 B, multi 17 B + k, `dl` 4 B per row: 3,231,784,544 B
- v5 (19 Nov 15:10, current): v4 + `ids` 8 B per row: 3,268,908,488 B

v5 - v4 = 37,123,944 = 8 x 4,640,493 exactly, so the size accounting is exact. v4 - v3 = S - M - N.
With P = S + R = 586,083,525 (oracle `postings` row count), T = 3,964,575 terms and 33,762,643 term
bytes this gives:

| quantity | value |
|---|---|
| singles S | 209.8M (35.8% of postings) |
| multis M | 83.4M |
| rows in multis R | 376.3M (4.51 per multi) |
| block entries S + M | 293.2M (0.50 per posting) |
| singles bytes | 1258.9 MB (38.5%) |
| multi fixed bytes (17 B) | 1417.5 MB (43.4%) |
| multi tf bytes | 376.3 MB (11.5%) |
| lexicon | 160.6 MB (4.9%) |
| dl + ids | 55.7 MB (1.7%) |
| postings arrays per posting | 41.67 bits |

The same check on MS MARCO (v3 layout, 1,075,884,875 B, `20261117-151301-msmarco-5000000.jsonl`)
only pins 4S + 18M = 799.1M, which happens to be nearly invariant to the S/M split, so it does not
identify S and M. The 150K and 400K prefixes measured directly (section 4.3) show the corpus order is
strongly clustered there (singles 27% of postings versus 46% when shuffled).

Size history in the result files, for the record: Wikipedia 7128.6 MiB (16 Nov), 6294.5, 2965.9,
3082.1, 3117.5 (19 Nov); MS MARCO 2230.8 MiB (16 Nov), 1932.1, 1026.0 (17 Nov 15:13). **The brief's
"2.2 GB on MS MARCO" is the 16 Nov Phase-1 layout** [V]. Estimated current size on MS MARCO 5M: v3
+ (S - M) + 7N, about 1.18 GB = 1.13 GiB [L].

### 2.3 Corpus statistics [V, read from the oracle databases]

| | Wikipedia (ParadeDB benchmarker) | MS MARCO 5M | cooking.SE |
|---|---|---|---|
| rows N | 4,640,493 | 5,000,000 | 92,050 |
| terms T | 3,964,575 | 1,261,348 | 76,898 |
| postings P | 586,083,525 | 200,909,722 | 7,000,837 |
| tokens | 1,330,790,989 | 287,852,881 | 11,456,607 |
| avg / median / max length | 286.8 / 107 / 44,543 | 57.6 / 51 / 289 | 124.5 / - / 4,323 |
| terms with df = 1 | 53.6% (0.36% of postings) | 53.2% (0.33%) | 49.6% |
| terms with df <= 4 | 78.1% (0.79%) | 78.3% (0.74%) | |
| terms with df <= 64 | 96.1% (2.67%) | 95.2% (2.40%) | |
| tf = 1 / <= 4 / <= 15 | 68.8% / 92.3% / 98.6% | 74.3% / 98.0% / 100.0% | |
| H(tf), H(tf given density band) | 1.77, 1.67 bits | 1.23, 1.16 bits | |
| Elias-gamma tf | 1.96 bits | 1.61 bits | |
| vocabulary growth exponent (Heaps) | 0.64 (50K to 4.64M docs) | 0.63 (400K to 5M) | |

Share of postings by term density p = df / N:

| p | Wikipedia | MS MARCO |
|---|---|---|
| <= 2^-16 | 2.8% | 2.6% |
| 2^-16 .. 2^-12 | 5.4% | 6.6% |
| 2^-12 .. 2^-8 | 18.1% | 24.2% |
| 2^-8 .. 2^-6 | 20.2% | 21.0% |
| 2^-6 .. 2^-4 | 24.3% | 15.5% |
| 2^-4 .. 2^-2 | 18.0% (208 terms) | 12.9% (43 terms) |
| > 2^-2 | 11.3% (29 terms) | 17.2% (14 terms) |

Half the postings are in terms denser than one row per block (p > 1/64); a few hundred terms hold
30%. tf by density band: the 29 densest Wikipedia terms have H(tf) = 4.19 bits (mean tf 9.2),
everything sparser than p = 1/8 sits at 1.2-1.7 bits.

Document lengths: in corpus order a 64-row Wikipedia block has a max/min length ratio of 377
(median), and its shortest row is 1.7% of the average length; on MS MARCO the ratio is 5.8. Exact
lengths cost: zeroth-order entropy 9.27 bits (Wikipedia) / 6.29 (MS MARCO); frame-of-reference per
64 rows 11.90 / 7.49; patched FOR 10.83 / 7.36; sorted by length 0.44 / 0.38.

### 2.4 The binomial model and how good it is [V]

For a term with density p the number of its rows in a block is Binomial(64, p). Summed over the real
df distribution this predicts S, M, R. Check against real postings:

- Shuffled row order: cooking.SE S 1,777,181 measured versus 1,775,858 predicted, M 945,616 versus
  946,396; MS MARCO 150K and Wikipedia 50K agree to 0.1% as well.
- Corpus order, Wikipedia: 7% fewer singles than the model (full corpus: 209.8M versus 234.8M, 11%
  fewer; postings bytes 3053 MB versus 3191 MB predicted, 4.5% less).
- Corpus order, MS MARCO: 39% fewer singles than the model (passages of one web page are adjacent).

So the model is exact for an order-agnostic layout and a slightly pessimistic upper bound for real
orders. Under it, 49.8% of Wikipedia multis have 2 rows, 19.4% have 3, 9.7% have 4; 47% of the rows
in multis are in multis of at most 4 rows.

Current cost per posting by density (model, Wikipedia): 48 bits for p < 2^-10, rising to 57-58 bits
at p between 2^-5 and 2^-6 (the 17-byte multi header on 2-3 row multis), falling to 11 bits for the
densest terms. The layout is worst exactly where most postings are.

### 2.5 Tantivy on the same corpora [V, file sizes on this machine]

`/Volumes/ExternalData/repos/open-search-bench/indexes/*/tantivy/` (tantivy-py 0.27.0, positions on,
text not stored):

| file | Wikipedia (7 segments) | MS MARCO 5M (1 segment) | cooking.SE |
|---|---|---|---|
| `.idx` docids + tf + skip/block-max | 1062.7 MB = 14.51 bits/posting | 327.9 MB = 13.06 | 10.3 MB = 11.81 |
| `.pos` positions | 1852.0 MB = 11.13 bits/position | 255.4 MB = 7.10 | 13.5 MB = 9.44 |
| `.term` dictionary | 105.3 MB | 15.5 MB = 12.3 B/term | 0.9 MB = 11.9 B/term |
| `.fieldnorm` | 4.6 MB (1 B/row, lossy) | 5.0 MB | 0.1 MB |
| total | 3048.8 MB | 624.0 MB | 25.3 MB |
| positions share | 60.7% | 40.9% | 53.3% |

("size MB" in the harness logs is MiB: 2907.6 MiB = 3048.8 MB.) Our 3.269 GB without positions is
2.8x Tantivy's non-positional 1.173 GB on Wikipedia. ParadeDB (pg_search 0.26.6) on the same corpus:
5110.0 MiB = 5.36 GB (`data/pw-paradedb.log`) [V].

---

## 3. Findings: literature and competing formats

### 3.1 The reference survey [V]

Pibiri and Venturini, "Techniques for Inverted Index Compression", ACM CSUR 53(6), 2020
(https://dl.acm.org/doi/fullHtml/10.1145/3415148, arXiv 1908.10598). Lists longer than 4,096
postings, docids in URL order, i9-9900K, single thread. Table 11 (bits per docid, ns per decoded docid):

| codec | Gov2 | ClueWeb09 | CC-News | note |
|---|---|---|---|---|
| VByte (Masked VByte decode) | 8.81, 0.96 | 9.20, 1.09 | 9.29, 1.03 | byte aligned |
| Opt-VByte | 3.89, 0.73 | 5.72, 0.92 | 6.42, 0.72 | variable partitions + bitmaps |
| BIC (interpolative) | 2.94, 5.06 | 4.43, 6.31 | 5.24, 6.97 | smallest, slowest |
| Elias delta | 3.74, 3.56 | 5.17, 3.72 | 6.36, 3.85 | |
| Rice | 4.08, 2.92 | 5.31, 3.25 | 5.82, 3.32 | |
| PEF (partitioned Elias-Fano) | 3.12, 0.76 | 4.99, 1.10 | 5.45, 1.31 | no prefix sum needed |
| DINT | 3.53, 1.13 | 5.35, 1.56 | 6.44, 1.65 | dictionary of gap patterns |
| Opt-PFor | 3.63, 1.38 | 5.46, 1.79 | 6.07, 1.53 | |
| Simple16 | 4.19, 1.53 | 5.85, 1.87 | 6.41, 1.89 | |
| QMX | 5.12, 0.80 | 7.29, 0.87 | 7.40, 0.84 | SIMD |
| Roaring | 6.63, 0.50 | 9.78, 0.71 | 9.49, 0.61 | universe-partitioned |
| Slicing | 4.31, 0.53 | 7.06, 0.68 | 7.78, 0.69 | universe-partitioned |

Gap codecs additionally pay about 0.5 ns per integer for the prefix sum. Tables 12 and 13 (ms per
query, average over 2 to 5+ terms, full result materialised, no ranking):

| | AND Gov2 / ClueWeb09 / CC-News | OR Gov2 / ClueWeb09 / CC-News |
|---|---|---|
| PEF | 2.9 / 13.5 / 21.2 | 69.8 / 207.9 / 226.2 |
| Opt-PFor | 3.5 / 16.3 / 23.8 | 67.7 / 191.3 / 200.2 |
| QMX | 2.5 / 11.8 / 18.6 | 53.0 / 155.2 / 168.6 |
| Roaring | 0.6 / 2.9 / 2.5 | 3.7 / 10.3 / 9.2 |
| Slicing | 1.0 / 4.5 / 4.3 | 5.2 / 15.3 / 14.8 |

Reading for us: the two universe-partitioned structures are 3x to 8x faster at AND and 13x to 25x
faster at OR than every list-partitioned codec, and pay 1.2 to 2.3 (Slicing) or 3.5 to 4.8 (Roaring)
bits per docid more than PEF. Our kernel is a universe-partitioned structure with 64-row slices; the
COUNT OR result (4089 QPS versus 203 for Tantivy) is this effect. The survey's sentence on why:
methods partitioned by universe "do not consider one-symbol-at-a-time operations" and intersection
speed of the others is "strictly correlated" with NextGEQ.

### 3.2 Elias-Fano family [V]

- Elias-Fano costs at most 2 + ceil(log2(u/n)) bits per element, less than half a bit above the
  optimum for a set drawn without structure; random access and skipping are constant time on average
  with forward pointers every q = 256 unary reads; scanning the upper bits costs about 100 ps per
  element and the final broadword select about 500 ps on a 3.4 GHz i7. Vigna, "Quasi-succinct
  indices", WSDM 2013, arXiv 1206.4300 and https://vigna.di.unimi.it/algoweb/EliasFano.pdf.
- Partitioned Elias-Fano, Ottaviano and Venturini, SIGIR 2014
  (https://pages.di.unipi.it/rossano/assets/pdf/papers/SIGIR14.pdf), Table 2, bits per docid /
  per frequency: Gov2 EF single 7.53 / 3.14, EF uniform (128) 4.63 / 2.58, EF optimal 4.10 / 2.38,
  Interpolative 4.03 / 2.33, OptPFD 4.72 / 2.55, Varint-G8IU 10.60 / 8.98; ClueWeb09 7.46 / 2.44,
  6.58 / 2.39, 5.85 / 2.20, 5.33 / 2.04, 6.42 / 2.56, 10.99 / 8.98. Optimal partitioning is 11%
  smaller than uniform on both.
- Clustered Elias-Fano, Pibiri and Venturini, TOIS 2017
  (https://pages.di.unipi.it/pibiri/papers/TOIS17.pdf): up to 11% smaller than PEF on Gov2 and 6.25%
  on ClueWeb09, 23% slower with small reference lists.
- PISA's defaults: block codecs use 128-posting blocks; Elias-Fano samples select0 every 512 zeros,
  select1 every 256 ones, uniform partitions of 128
  (`/Volumes/ExternalData/repos/_ext/pisa/include/pisa/global_parameters.hpp`,
  `codec/block_codecs.hpp`).

### 3.3 SIMD codecs and decode speed by instruction set [V unless marked]

| codec / operation | speed | hardware | source |
|---|---|---|---|
| SIMD-BP128 with differential coding | 2300 M ints/s (1.5 cycles/int), unpack alone up to 6000 M/s for width <= 8 | i7-2600, SSE2 | Lemire and Boytsov, arXiv 1209.2137 |
| SIMD-FastPFOR | 1700 M ints/s | same | same |
| Stream VByte | 1.1 to 4.0 billion ints/s; 2x varint-G8IU | i7-4770 Haswell | Lemire, Kurz, Rupp, arXiv 1709.08990 |
| Stream VByte, NEON | 1.1 billion ints/s on Cortex-A57 (2017); 33-41 GB/s decode on Apple M4 Max; NEON delta decode 15-24 GB/s on M4 (v3.2.0) | ARM | lemire.me 2017-10-27; github.com/fast-pack/streamvbyte README and releases |
| NewPFor vertical layout | 3716-4222 M ints/s AVX2 versus 3400-3834 SSE | i7-4770K | Ao, Liu, Wang 2015 (Table 2) |
| varint-G8IU | 4374-4740 M ints/s AVX2 | same | same |
| simdcomp | "4 billion+ integers per second, 0.3 cycles/int on Skylake" | x86 | fast-pack.github.io/simdcomp [L, project page] |
| AVX-512 bit-unpack versus AVX2 | 1.0x to 1.7x | Xeon Gold 6330 | Velox discussion 4918 |
| bitset to indices | tzcnt loop 0.95-1.5 ns per set bit; AVX-512 vpcompressd 0.57-1.0; AVX-512 VBMI2 vpcompressb 0.29 | Skylake-X, Tiger Lake | lemire.me 2022-05-06 and 2022-05-10 |
| Roaring 2-by-2 intersection | 0.09-1.43 cycles per input value, SIMD 2-2.6x over scalar | x64, AVX2 | Lemire et al., arXiv 1709.07821 (Tables 7, 10) |

Tantivy decodes postings with `BitPacker4x` only: 128 integers, SSE3 or NEON, no AVX2 or AVX-512
path (`/Volumes/ExternalData/repos/_ext/tantivy/Cargo.toml` line 63, features = ["bitpacker4x"];
https://github.com/quickwit-oss/bitpacking `src/bitpacker4x.rs`). PlanetScale reports TIN 1.3x to
1.5x faster on i7i (AVX-512) than on i8g (Graviton4) and attributes it to register width
(https://planetscale.com/blog/tin-v106).

Short sequences: on sequences with median length 166, SIMD-BP128 needs 12.25 bits per integer where
an 8-element bit-packer with 4-bit selectors needs 8.24 and a DP-partitioned one 7.50 (entropy
6.92); 128-integer blocks waste bits when the list is short or locally variable. Nardini, Rizzo,
Rulli, Venturini, "Compact and Efficient Indexes for Learned Sparse Retrieval", arXiv 2610.12300
(October 2026), Table I. The same paper fuses decoding with scoring and uses per-component 4-bit
codebooks for values. 96% of our terms have df <= 64, so this regime matters for the tail.

### 3.4 Universe-partitioned structures [V]

- Roaring: 2^16-wide chunks; array container up to 4096 16-bit values, 8 kB bitset above, run
  containers. arXiv 1709.07821.
- Slicing (Pibiri, DCC 2021, https://pages.di.unipi.it/pibiri/papers/DCC21.pdf): chunks of 2^16,
  blocks of 2^8; a block is a sorted array of 8-bit values if it has fewer than 31 elements, else a
  256-bit bitmap; 64-bit header per chunk, 2 bytes per non-empty block. Bits per integer 4.31 / 7.06
  / 7.78 against PEF 3.12 / 4.99 / 5.45 and Roaring 6.63 / 9.78 / 9.49; pairwise AND 0.32 / 1.67 /
  1.78 ms against PEF 2.48 / 12.54 / 19.72. "The distribution of the cardinality of sparse blocks
  goes as a power law", so the case of at most 8 elements dominates.
- BitFunnel (Goodwin et al., SIGIR 2017, https://dl.acm.org/doi/pdf/10.1145/3077136.3080789):
  bit-sliced signatures, 11.69 to 38.43 bits per posting against PEF's 6.15 to 7.64 on Gov2 length
  shards, false positive rate 1.6% to 4.3%, 1.5x to 8x PEF's QPS, conjunctive matching only, no tf.
  It shards by document length. Not usable for exact BM25, but its "rank r rows" (a bit covering
  2^r documents) are the same idea as superblock presence bits.

### 3.5 Entropy coding and dictionaries [V]

- ANS: Moffat and Petri, WSDM 2018 (https://www.cs.ru.nl/~arjen/RSDS2019/RU_RSDS_2019_paper_33.pdf),
  Table 5 bits per symbol, gaps / frequencies: Gov2 OptPFOR 3.621 / 2.391, Interp 3.047 / 2.245,
  Packed+ANS2 2.979 / 1.830; news 3.292 / 1.757, 2.918 / 1.684, 2.734 / 1.323. Table 6: Gov2 index
  3.678 GiB against EF-opt 4.114 and OptPFOR 4.591, but ranked AND 17.1 ms and WAND 29.4 ms against
  7.7 / 13.2 (EF-opt) and 6.2 / 12.0 (OptPFOR). So 10% smaller than EF-opt for 2.2x slower queries;
  the frequency stream gains most (1.83 versus 2.39 bits).
- DINT (Pibiri, Petri, Moffat, WSDM 2019): 3.53 / 5.35 / 6.44 bits and 1.13-1.65 ns per integer in
  the survey's Table 11; in the same cluster as Opt-PFor.

Neither is worth its decode cost for us; the tf numbers show what a context model can still take
out of frequencies (about 0.5 bit).

### 3.6 Lucene 9 / 10 [V]

- Lucene 10.2 (released April 2025; GITHUB#14133 merged January 2025): a block of postings is stored as a bit set when that is
  smaller than FOR deltas; one flag byte: positive = bits per value, negative = bit set length in
  longs, 0 = consecutive ids. "FOR makes nextDoc() a bit faster while the bit set approach makes
  advance() sometimes faster and intoBitSet() much faster", decision made "purely based on storage
  efficiency". Release note: "This change also saves a bit of storage."
  https://lists.apache.org/thread/8tpgtbsoo1s6twoqqczdmyj1w10ch2y2,
  https://lucene.apache.org/core/corenews.html
- Lucene 10.4 (GITHUB#15160): block size 128 to 256, skip data every 256 and 8,192 postings (two
  levels, inlined), "many queries 10-15% faster, some 35%".
  https://lucene.apache.org/core/10_4_0/changes/Changes.html
- Format (Lucene104PostingsFormat javadoc): doc deltas packed without patching, frequencies packed
  with patching, tail block as VInts with tf = 1 folded into the low bit of the delta, impacts
  (competitive (freq, norm) pairs) per skip level, and `SingletonDocID`: a term with one document
  stores the doc id in the term dictionary instead of a file pointer.
  https://lucene.apache.org/core/10_5_1/core/org/apache/lucene/codecs/lucene104/Lucene104PostingsFormat.html
- The same change is an open issue in Tantivy (#2612, opened April 2025 by Lucene's Adrien Grand,
  still open March 2026). https://github.com/quickwit-oss/tantivy/issues/2612

### 3.7 Tantivy and ParadeDB's fork [V, local source]

- Blocks of 128 doc ids, bit-packed deltas; tf bit-packed at the width of the block's largest tf, no
  patching; skip entry per block: last doc (u32), doc bits (u8), tf bits (u8), tf sum (u32, with
  positions), block-max as the (fieldnorm id, tf) pair of the best-scoring document (2 B); the last
  partial block is VInt. `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/skip.rs`,
  `serializer.rs`. Lists shorter than 128 (over 96% of our terms) are therefore entirely VInt.
- Lengths are one byte through a 256-entry table (`src/fieldnorm/code.rs`), which is why Tantivy and
  ParadeDB score 0.96 against the exact oracle.
- ParadeDB's fork (paradedb/tantivy, 2026-11-17) adds two optional per-term files: `.pnorm`, one
  fieldnorm byte per posting in posting order, and `.bmap`, a whole-segment bitmap for terms with
  density >= 10% and df >= 128 (`src/postings/term_norms.rs`, `term_bitmaps.rs`,
  `src/index/index_meta.rs` `BitmapPostingsConfig`). ParadeDB's posts explain them: fieldnorm
  lookups were 83% of page accesses for a single-term top-10 (1,513 of 1,824 pages; 30 after the
  change) at +9% index size on Hacker News; bitmaps for terms above 10% density "halved p99 latency"
  for COUNT. https://www.paradedb.com/blog/opening-a-closed-tin and `-part-2`. PlanetScale says the
  0.26.0 changes grew ParadeDB's Stack Exchange index from 52.1 GB to 67.3 GB.

### 3.8 PlanetScale TIN [V for quotes; see tin.md for the teardown]

- Postings are 48-bit ctids in a two-level bitmap: 256-bit page-level bitmaps (which heap pages
  contain the term) and a small offset bitmap per page. "High-frequency terms approach 1 bit per
  posting, medium-frequency terms settle around 7 bits per posting, and rare-frequency terms can
  approach 25 bits per posting. Terms that appear only once are not stored as bitmaps at all."
  https://planetscale.com/blog/introducing-tin
- Index sizes on the 150M-document, 85 GB Stack Exchange corpus: TIN 50.7 GB, ParadeDB 0.25.2 52.1
  GB, pg_textsearch 41.5 GB, GIN 28.0 GB. Build 8m10s in 32 GB for TIN.
- Data read per query (TIN v1.0.6 post): TIN_FULL 34 MB (conjunction), 106 MB (disjunction), 37 MB
  (phrase); ParadeDB 44 / 128 / 73 MB.

Three engines independently moved to bitmaps for dense terms within 20 months (Lucene 10.2, TIN,
ParadeDB 0.26). That part of our design is no longer a differentiator; the 64-row bound granularity
and exactness are.

### 3.9 Block-max metadata in the literature [V]

- BMP (Mallia, Suel, Tonellotto, SIGIR 2024, arXiv 2405.01117): one 8-bit block-max per (term,
  block of b docids), stored sparsely; SPLADE on MS MARCO at b = 64: forward index 4.3 GB, block-max
  index 3.7 GB raw / 2.3 GB compressed; the raw block-max index is 1.5x to 2.5x faster than the
  compressed one. Scoring uses a per-block mini inverted index with log2(b)-bit document offsets.
- PISA: `wand_data_raw` keeps a float max score and a u32 last docid per (possibly variable-size)
  block; `wand_data_compressed` quantises scores and Elias-Fano codes (docid << bits | score).
  `/Volumes/ExternalData/repos/_ext/pisa/include/pisa/wand_data_raw.hpp`, `wand_data_compressed.hpp`.
- Superblock pruning (Carlson et al., SIGIR 2025, arXiv 2504.17045; LSP, arXiv 2602.02883): store
  per-term maxima for superblocks of c blocks and prune top-down.
- Tantivy and Lucene store bounds as (freq, norm) pairs, so the bound survives a change of k1, b
  and average length; ours bakes k1 and b into the byte.

### 3.10 Row order [V; details in reordering.md]

- Recursive graph bisection, reproducibility study (Mackenzie et al., ECIR 2019,
  https://www.antoniomallia.it/uploads/ECIR19b.pdf), Table 2, bits per docid / per frequency with
  PEF: Wikipedia random 8.03 / 2.20, natural 7.83 / 2.17, BP 6.17 / 2.03 (LogGap 5.12, 4.76, 3.13);
  Gov2 7.96, 4.37, 3.67; ClueWeb09 7.69, 6.12, 5.49; CC-News 6.06, 3.38, 3.31. BP takes 21% off
  Wikipedia docids. Their Wikipedia random-order PEF figure, 8.03, is what my model gives for
  Elias-Fano on our Wikipedia (8.03); the snapshot and tokenisation differ, so the exact agreement
  is partly luck, but it says the model is in the right place.
- Ordering or partitioning documents by size improves compression and conjunctive throughput; Kane
  and Tompa, "Distribution by Document Size", LSDS-IR 2014
  (https://cs.uwaterloo.ca/~fwtompa/.papers/lsdsir2014_final.pdf) recommend *distributing*
  (partitioning) by size with any order inside a partition and leave ranking as future work.

### 3.11 Positions [V; details in positions.md]

Yan, Ding, Suel, SIGIR 2009: "position data in the index is significantly larger (by a factor of 3
to 5) than the docID and frequency data"; the best adaptive methods are 10-15% under plain codes.
Catena et al., ECIR 2014: Gov2 has 4.69B postings and 16.58B positions.

### 3.12 Numbers I looked for and did not find

Bits per posting for a BM25 index of MS MARCO passages in PISA or Lucene (found only the index
statistics: 2,660,824 terms and 266,247,718 postings for 8.8M passages, Mallia et al., SIGIR 2022,
Table 1; and Anserini's "12 GB" for a non-positional Lucene index of the 138M-passage MS MARCO v2);
AVX-512 or SVE numbers for Elias-Fano decoding; any published size for TIN's postings without
positions.

---

## 4. Analysis of our layout

### 4.1 The floor

Docid entropy per posting for a term of density p is H(p)/p, about log2(1/p) + 1.44 bits. Weighted
by the real df distribution: Wikipedia 7.62 bits, MS MARCO 7.81. tf adds its conditional entropy,
1.67 and 1.16. Total 9.29 and 8.97 bits per posting. These are floors for any code that does not
exploit row order. With rows ordered by length the same calculation on the measured (density band x
length bin) profile gives 6.62 for Wikipedia docids (13% less) and 7.75 for MS MARCO (1% less) [U,
model; the sample measurement in 4.3 agrees on LogGap].

### 4.2 Modelled bits per posting for candidate encodings [U, model on real df/tf]

Docid part only (plus bounds where stored); tf is separate: entropy 1.67 / 1.16, gamma 1.96 / 1.61,
"flag + nibble" 2.5 / 2.0 (section 4.5).

| design | Wikipedia | Wikipedia, length-sorted | MS MARCO |
|---|---|---|---|
| D0 current (includes 8-bit tf and bound) | 43.56 | 38.28 | 42.05 |
| D1 block entries: gap-coded block ids, 2-5 bit shape code, 6-bit row offsets or a mask, 4-bit bound | 11.49 | 9.93 | 11.75 |
| D2 same without stored bounds | 9.33 | 8.17 | 9.46 |
| D3 Elias-Fano on row ids, bitmap where denser (ideal local parameters) | 8.03 | 7.02 | 8.21 |
| D4 block entries with entropy-coded count and enumerative row sets | 7.78 | 6.74 | 8.00 |
| Bernoulli entropy | 7.62 | 6.62 | 7.81 |

Reading: Elias-Fano directly on row ids is 1.3 bits better than the obvious "compact the existing
block entries" design, because it does not pay separately for a block gap, a count and a 6-bit
offset. Its low bits contain the in-block offset when it uses at least 6 of them, so the block
algebra is recovered by grouping decoded rows on row >> 6. Enumerative coding of row sets (D4) is
within 0.2 bits of entropy but buys only 0.25 bits over D3 and needs a combinatorial decode; not
worth it.

Recommended tiered design with realistic directory overhead (64 bits per 128-posting chunk; masks
plus a 4-bit rank directory per block for dense terms; hapax inline), Wikipedia model:

| | bits/posting | MB |
|---|---|---|
| docids | 8.71 | 638 |
| tf (flag + nibble or fixed width) | 2.51 | 184 |
| subtotal, bounds derived (B3) | 11.22 | 822 |
| + bounds, 2 bits per single-row entry, 4 per multi-row, u8 per block for dense terms (B1') | about 12.6 | about 925 |
| + bounds, 4 bits per entry (B1) | 13.40 | 982 |
| + bounds, 8 bits per entry (B0, today's precision) | 15.58 | 1141 |
| Tantivy `.idx`, measured | 14.51 | 1063 |
| current, measured | 41.67 | 3053 |

MS MARCO model: 10.86 (B3), about 12.3 (B1'), 13.16 (B1), 15.46 (B0); Tantivy 13.06 measured.
By density band (Wikipedia, docids): 1.5 bits for p >= 1/2, 3.0 for 1/4-1/2, 6.3-7.0 for 1/16-1/4
(masks cost 1/p there; Elias-Fano would be 4.8-5.9), 7.9-9.9 for 2^-7 to 2^-5, 12-17 for 2^-14 to
2^-10, 20-27 for the rarest multi-posting terms, 0 for hapax (4 bytes in the lexicon). That matches
TIN's public "1 / 7 / 25 bits" for high / medium / rare terms.

At 32x the rows with the same densities the model moves by less than 0.2 bits per posting; the
sample-to-full-corpus comparison suggests +0.05 to +0.1 bits per doubling of N from the rare tail.

### 4.3 Exact size-only checks on real postings [V]

Prefixes of the benchmark corpora in corpus order, plus three permutations. Bits per posting, docids
only, dense terms (p >= 0.1) as masks, hapax inline. EF128 = Elias-Fano chunks of 128 postings with
a 64-bit directory entry; BLK = D1 without bounds; BLKenum = D4.

| sample | order | LogGap | EF128 | BLK | BLKenum | entries per posting |
|---|---|---|---|---|---|---|
| cooking.SE 92K | corpus | 3.84 | 6.94 | 7.65 | 7.12 | 0.372 |
| | length-sorted | 3.71 | 6.77 | 7.50 | 6.95 | 0.358 |
| | shuffled | 3.98 | 6.95 | 7.73 | 7.20 | 0.389 |
| MS MARCO 150K | corpus | 4.51 | 8.65 | 8.84 | 8.11 | 0.436 |
| | length-sorted | 5.55 | 8.62 | 9.61 | 8.84 | 0.558 |
| | quarter-octave length classes, corpus order inside | 5.14 | 8.62 | 9.34 | 8.61 | 0.514 |
| | shuffled | 5.70 | 8.66 | 9.71 | 8.93 | 0.574 |
| Wikipedia 50K | corpus | 5.43 | 8.44 | 9.31 | 8.50 | 0.540 |
| | length-sorted | 4.74 | 7.94 | 8.72 | 7.91 | 0.453 |
| | quarter-octave classes | 4.67 | 7.95 | 8.66 | 7.86 | 0.445 |
| | shuffled | 5.65 | 8.45 | 9.50 | 8.68 | 0.567 |

Same samples, corpus order, alternative chunk codecs: FOR-128 on gaps 7.56 / 9.53 / 9.16; patched
FOR-128 7.28 / 9.21 / 8.80; plain VByte gaps without tiers 9.48 / 10.56 / 10.83. So bit-packing is
0.6 to 0.9 bits per posting above Elias-Fano, patched bit-packing 0.35 to 0.55.

With tf (flag + nibble + escape: 2.14 / 1.99 / 2.44 bits) the totals are 9.08 / 10.64 / 10.88 bits
per posting against 36.33 / 40.66 / 42.80 for the current layout on the same postings: 4.0x, 3.8x,
3.9x before bounds, 3.6x, 3.4x, 3.5x with B1' bounds (+1.02 / +1.19 / +1.35).

Three things this table says that the model cannot:

1. Uniform Elias-Fano chunks are insensitive to row order. MS MARCO's corpus order has 21% lower
   LogGap than a shuffle and EF128 gains 0.01 bit from it; Wikipedia's length order has 13% lower
   LogGap and EF128 gains 6%. The clustering is at the scale of a few adjacent rows, below what a
   128-posting chunk parameter can see.
2. Block-entry formats do see it (BLK 9.71 to 8.84 on MS MARCO, BLKenum 8.93 to 8.11, entries per
   posting 0.574 to 0.436) because adjacent rows fall into one mask.
3. Length ordering helps Wikipedia, does little on Stack Exchange text and destroys MS MARCO's
   corpus-order clustering if the codec could have used it.

### 4.4 Bounds: cost and how loose a derived bound is [V]

Cost of stored bounds is per block entry, and there are 0.37 to 0.57 entries per posting, so 8 bits
per entry is 3.0 to 4.6 bits per posting: a third of the compressed index.

Looseness of derived bounds, ratio to the exact bound max over the entry's rows of tf_part(tf, dl),
k1 = 1.2, b = 0.75, over all block entries (mean / p90 / p99):

| row order | bound formula | cooking.SE | MS MARCO 400K | Wikipedia 50K |
|---|---|---|---|---|
| corpus | f(max tf of entry, min length in the 64-row block) | 1.83 / 2.75 / 5.82 | 1.33 / 1.63 / 2.03 | 3.09 / 5.96 / 18.2 |
| corpus | f(max tf of entry, min length among the entry's rows) | 1.032 / 1.14 / 1.42 | 1.014 / 1.03 / 1.28 | 1.032 / 1.04 / 1.59 |
| fully length-sorted | block-level formula | 1.002 / 1.003 / 1.03 | 1.000 / 1.000 / 1.004 | 1.008 / 1.012 / 1.18 |
| quarter-octave length classes (43 / 26 / 48 classes), corpus order inside | block-level formula | 1.032 / 1.07 / 1.17 | 1.026 / 1.06 / 1.08 | 1.045 / 1.10 / 1.31 |
| octave classes (13 / 9 / 14) | block-level formula | 1.126 / 1.27 / 1.54 | 1.119 / 1.22 / 1.34 | 1.167 / 1.39 / 1.92 |

- Row 1 reproduces the failure described in commit 7d4f0cb ("for common words every bound sat far
  above any real score"): in corpus order a block's shortest row has nothing to do with the row that
  has the term.
- Row 2 says pairing within the entry is fine on average (3%); it fails for dense terms, whose
  entries cover many rows (multis: 8.5% / 3.8% / 12.6% loose on average, and this average is
  dominated by small multis). Dense terms should therefore keep an explicit bound per block, which
  is cheap for them (8 bits per block is at most 1.25 bits per posting at p >= 0.1).
- Rows 3 and 4 say that if blocks are length-homogeneous the block-level formula is as good as the
  stored byte, with no storage and with k1, b and avgdl applied at query time.

These are static ratios. Their effect on blocks visited and QPS is not measured (experiment E3).

### 4.5 Term frequencies

Today 8 bits each (plus a side table for tf >= 255). Options, bits per posting on Wikipedia /
MS MARCO from the measured histograms:

| code | Wikipedia | MS MARCO | note |
|---|---|---|---|
| entropy given density band | 1.67 | 1.16 | floor |
| Elias-gamma | 1.96 | 1.61 | bit-serial |
| flag bit (tf > 1) + nibble for those + escape | 2.5 (sample 2.44) | 2.0 | rank-addressable, flag doubles as "all tf = 1" bound class |
| best fixed width per term + escapes | 3.3 | 2.5 | simplest |
| width of the largest tf per 128 postings (Tantivy) | about 4.5-5 [U] | | 1.4% of Wikipedia tfs are >= 16, so 84% of 128-blocks contain one |
| ANS with two-dimensional contexts | minus 0.5 from OptPFOR in the literature | | 2x slower queries |

For the few terms with p >= 1/2 (6.6% of Wikipedia postings, 12.1% of MS MARCO) tf is large (H =
4.2 bits) and a fixed width of 4 to 6 bits per row is right. Storing those as bit planes next to the
mask (plane j = bit j of tf - 1, 5 to 7 words per block in one cache line) costs the same bits as
packed nibbles at p near 1 and removes the popcount-rank indirection; it also allows word-parallel
"tf >= t" tests inside a block. Worth a microbenchmark because exact scoring of dense terms is where
we spend time that TIN skips by default (it omits terms above 10% density from scores).

### 4.6 Lexicon, lengths, ids [V measurements]

- Front coding on the real sorted vocabularies: blocks of 16 terms, suffix bytes + 1 header byte per
  term + 4 bytes per block: 4.18 B/term (Wikipedia), 4.43 (MS MARCO); blocks of 32: 3.87 / 4.13.
  Mean shared prefix with the predecessor 5.96 / 5.50 bytes of 8.52 / 8.33.
- Metadata: df as a varint 1.03 B/term; postings length for df > 1 about 0.5 B/term; hapax row + tf
  inline 4 B for 53.6% of terms = 2.14 B/term. Total about 7.9 B/term against 40.5 now and 12.3 for
  Tantivy. Wikipedia lexicon 160.6 MB to about 31 MB; MS MARCO 50.9 to about 10 MB.
- At 150M rows with a Heaps exponent of 0.63-0.64 a Wikipedia-like corpus has about 36M terms: 1.46
  GB at 40.5 B/term, 0.29 GB at 8 [U].
- Lengths, exact: patched FOR per 64 rows 10.83 bits per row (Wikipedia), 7.36 (MS MARCO), against
  32 now and 8 for Tantivy's lossy byte. One block's lengths are then about 90 bytes, contiguous.
- Ids: in the benchmark they are 0..N-1 (free). Under Postgres a ctid per row in heap order packs as
  a 48-bit base plus page delta and offset per row, on the order of 12-16 bits per row [U]; TIN's
  approach removes the map entirely by making the ctid the row address.
- Per-row total 12 B to about 3 B: 1.8 GB to 0.45 GB at 150M rows [U].

### 4.7 Positions [V computation; see positions.md for the design space]

From the oracle's (tf, dl) of every posting:

| | Wikipedia | MS MARCO |
|---|---|---|
| Tantivy `.pos`, measured | 11.13 bits/position, 1852 MB | 7.10, 255 MB |
| Elias-Fano per posting with universe dl and count tf (both already stored, so no header) | 9.11, 1515 MB | 6.63, 238 MB |
| log2 C(dl, tf), uniform positions | 7.90, 1315 MB | 5.52, 199 MB |
| share of tokens in tf = 1 postings | 30.3% | 51.8% |

A tf = 1 posting needs log2(dl) bits whatever the code. Realistic saving against Tantivy: 7% to
18% with a simple parameter-free code, up to 22-29% at the floor. Random access needs a sampled
offset per chunk because a posting's position length depends on its row's length.

### 4.8 Predicted totals

Wikipedia 4.64M rows:

| | now | proposed, stored B1' bounds | proposed, length classes + derived bounds | Tantivy | ParadeDB |
|---|---|---|---|---|---|
| postings (docid, tf, bounds) | 3053 MB | about 925 | about 765 | 1063 (`.idx`) | |
| lexicon | 161 | about 31 | about 31 | 105 | |
| lengths + ids | 56 | about 13 | about 13 (ids are a permutation) | 5 (lossy) | |
| non-positional total | 3269 | about 970 (3.4x smaller) | about 810 (4.0x) | 1173 | |
| positions | none | about 1515 | about 1515 | 1852 | |
| total with positions | | about 2.5 GB | about 2.3 GB | 3.05 GB | 5.36 GB |

MS MARCO 5M: non-positional about 330 MB against an estimated 1180 now and Tantivy's 348; with
positions about 570 against 624.

So: 3.4x to 4x smaller than today, 0.7x to 0.95x of Tantivy without positions, 0.75x to 0.9x with
positions, under half of ParadeDB's Postgres index. Anything better needs row reordering (BP: 21%
off docids on Wikipedia in the literature) or lossy positions.

150M Stack Exchange rows [U, estimate from the cooking.SE sample scaled by bytes per document, 653
versus 567]: postings about 76 per document at about 11.5 bits, positions about 110-125 tokens per
document at about 7.5 bits, 3 B of per-row arrays: about 14-15 GB without positions, about 30 GB
with, against TIN 50.7 GB and ParadeDB 52.1-67.3 GB. The current layout would need about 45-48 GB
before positions. With 24 GB of shared buffers (the benchmark setting) a 15 GB non-positional index
is fully cached; TIN's is "about twice the size of the shared buffers".

Cross-check per (term, document) pair with positions: ours would be about 4.2 B on Wikipedia (12.6
bits + 2.27 positions at 9.1 bits) and about 2.8 B on Stack Exchange text (10.1 bits + 1.64
positions at about 7.5 bits). tin.md reports third-party probes of TIN at about 8.3 B per pair on a
100K-row Wikipedia and 4.7 B on 1M Stack Exchange rows [L, via tin.md]. Same ratio as above, about
0.5x to 0.6x of TIN.

---

## 5. Ideas for our kernel, ranked

### Idea 1. Tiered bit-packed postings: masks for dense terms, 128-posting chunks for the rest, hapax inline

**Mechanism.** Per term, chosen by df at segment build:
- *Dense* (p >= about 0.1, a few hundred terms, 20-26% of postings): today's u64 masks but indexed
  directly by block number, so no `m_blocks` (4 B), no binary search, a cumulative popcount every 8
  blocks instead of `m_tf_off` (4 B), a u8 bound per block in a dense array that SIMD can sum
  (BMP's raw block-max array).
- *Everything else*: chunks of 128 row ids, each Elias-Fano coded with its own parameter (or
  bit-packed gaps as a first version), a contiguous skip directory (first row, bit offset: 64 bits
  per chunk). Decoding yields rows in order; grouping on row >> 6 yields the same (block, mask)
  stream the kernel consumes today, so AND / OR / NOT / COUNT code is unchanged above the iterator.
- *df = 1*: row and tf inside the lexicon entry (Lucene's SingletonDocID, TIN does the same).
- *tf*: one flag bit per posting (tf > 1), a nibble stream for flagged postings, escapes for tf >
  16; fixed width (or bit planes, 4.5) for the dense tier.
- Physical layout: per chunk [row bits | tf flags | bound codes] together so that a walk and a block
  score each touch one page; nibbles and positions in separate streams.

**Expected gain.** Postings 41.7 to 11.2 bits per posting before bounds (3.7x), 12.6 with B1'
bounds (3.3x). Exact on real samples: 9.1 / 10.6 / 10.9 against 36.3 / 40.7 / 42.8. Memory traffic of
an OR walk falls from 29 bits per posting to about 10-11; a COUNT walk from 25 to about 9. Seeks
become O(1) for dense terms and a directory search plus one chunk for the rest.

**Smallest experiment.** (E1) A size-only encoder fed by `Index::for_each_posting`, printing bits
per posting per tier and per density band for EF128, FOR128, patched FOR, optimal-partition
Elias-Fano and the block-entry form, on MS MARCO 5M and Wikipedia; half a day, minutes to run. Kill
if Wikipedia comes out above 12.5 bits before bounds. (E2) A walk microbenchmark on real lists:
current arrays versus EF128 versus FOR128 versus masks, ns per posting and per entry, with the
accumulator array sized as at 150M rows (2.3M blocks) so that the scatter, not the decode, is in
cache-miss territory; one to two days. Kill Elias-Fano in favour of bit-packing or block entries
for the mid band if it is more than 2x slower per entry there.

**Extrapolation.** Bits per posting depend on term densities, not on N, except the rare tail (+0.05
to +0.1 bit per doubling). Run E1 at 0.5M, 1M, 2M, 4.6M rows and fit; rerun E2 once on an i7i and an
i8g instance, because the literature numbers for Elias-Fano are scalar and the mask tier is where
AVX-512 (8 blocks per instruction, VPOPCNTQ) and NEON (2 blocks) differ.

**Risks / what a reviewer says.** "You are fast because your arrays are fat." Per-posting decoding
of about 1 ns replaces a direct load; the bet is that at scale the walk is bound by the accumulator
scatter and by memory traffic, which shrinks 3x. Unmeasured. Also: three forms instead of two, and
merges must decode and re-encode.

### Idea 2. Make bounds cheap in host row order

**Mechanism.** (a) Dense tier: exact u8 per block (cheap there). (b) Chunk tier: a code per block
entry in a per-chunk side stream consumed in walk order: 2 bits for a single-row entry (a per-term
codebook of 4 upper-bound levels, placed by Lloyd-Max on the term's own bound distribution and
rounded up), 4 bits for a multi-row entry. (c) Optionally a max-bound byte per chunk in the
directory for skipping whole chunks once a threshold exists.

**Expected gain.** Bounds from 4.0 bits per posting today (and 4.35 if kept at 8 bits in the new
format) to 1.0-1.4. This is the difference between 15.6 bits (above Tantivy) and 12.6 (13% under).

**Smallest experiment.** (E3) No format change: at build time round the stored bytes up to 6, 4, 3,
2, 1 and 0 bits (0 = the term's maximum), with uniform and with per-term quantile levels, and record
blocks scored per query and QPS on the three corpora. Half a day. Kill criterion for 2-bit singles:
more than 5% QPS loss; then use 4 bits everywhere (+2.2 bits per posting, still 13.4 total).

**Extrapolation.** Blocks scored per query as a function of bound precision is a property of score
distributions; check it at two corpus sizes. If precision matters more at 150M (more blocks compete
near the threshold) it will show as a steeper curve at 4.6M than at 0.5M.

**Risks.** Per-term codebooks are 4 to 16 bytes per term, only worth it above a few hundred
postings. The single-row/multi-row distinction requires decoding rows before bounds, which the
walk does anyway.

### Idea 3. Length-class row partitioning, with bounds derived instead of stored

**Mechanism.** Inside an immutable segment, order rows by length class (floor(4 log2 dl), about 45
classes with fixed global boundaries so merges concatenate class by class), host order inside each
class. Then every 64-row block has a length spread of at most 19%, and the bound of any entry is
f(largest tf in the entry, the class's shortest length), computed at query time from tf, which the
walk reads anyway. No bound bytes, nothing baked: k1 and b become query-time parameters, the
"scale by avgdl ratio" rule disappears, and the length array compresses to under half a bit per row.
See reordering.md for length order as a reordering baseline; the point here is what it does to
storage.

**Expected gain.** Measured: derived bound within 2.6% to 4.5% of exact on average (p90 5.5% to
9.6%) with zero bytes. Size: removes the 1.0-1.4 bits of Idea 2 (to about 10.4 bits per posting on
Wikipedia, 4.0x smaller than today), plus 6% on Wikipedia docids with uniform Elias-Fano and up to
13% with an adaptive code; about 2% on Stack Exchange text; nothing on MS MARCO. The current layout
itself shrinks 9.6% on the Wikipedia sample just from the reorder (42.80 to 38.70 bits per posting).

**Smallest experiment.** (E4) Harness only: sort the corpus by token count (and by class with
corpus order inside) before feeding the builder. Predictions: Wikipedia index about 8-12% smaller
with today's code, MS MARCO about 4% larger; then replace the stored byte at build time by the
derived value and compare blocks scored and QPS with the exact byte. One day. Kill if the derived
bound scores more than 1.3x the blocks.

**Extrapolation.** Length dispersion is a corpus property. Measure the Stack Exchange dump's length
distribution first; questions and answers mixed suggests a heavy tail (cooking.SE: max 4,323,
average 124).

**Risks / reviewer.** Host order is lost across classes: a host filter bitmap in host order must be
permuted (a per-query cost proportional to selected rows, or a cached translation), heap fetches
for large result sets are no longer in page order, and the ids map is a permutation (about 23-28
bits per row) rather than a monotone sequence. TIN's whole pitch is the opposite choice. On corpora
whose host order is clustered (MS MARCO: LogGap 4.51 versus 5.14 after class partitioning) it
throws compression away once the codec can use clustering. Prior art for the ordering itself:
Kane and Tompa 2014, BitFunnel's length shards, Lucene index sorting.

### Idea 4. Front-coded lexicon with inline singletons; packed per-row arrays

**Mechanism.** Blocks of 16 or 32 front-coded terms, a small array of 8-byte block-head prefixes for
the top-level search, per-term metadata as varints, postings of df = 1 terms inline (see
dictionary.md for structure and for fuzzy/prefix/regex). Lengths as patched FOR per 64 rows (exact).
Ids as FOR per 64 rows, or page-delta + offset for ctids.

**Expected gain.** 40.5 to about 8 B/term (measured components: 4.18 + 1.03 + 0.50 + 2.14); lengths
32 to about 11 bits; ids 64 to about 12-16 bits. Wikipedia 216 MB to about 45 MB. At 150M rows about
2.5 GB saved (lexicon 1.46 to 0.29 GB, per-row arrays 1.8 to 0.45 GB), and the lexicon stops being
15% of the index once postings shrink.

**Smallest experiment.** (E5) Encode the existing `lex_bytes` and `dl` in a test, print bytes, time
1M lookups against the current binary search. Half a day. Kill: none plausible.

**Extrapolation.** Terms grow as N^0.63; fit on prefixes of the corpus.

**Risks.** None on size. Lookup has one more indirection; a cold lookup touches 2 pages instead of
about 20.

### Idea 5. Positions as (dl, tf)-parameterised Elias-Fano

**Mechanism.** For a posting with tf occurrences in a row of length dl, store positions as
Elias-Fano with universe dl and count tf; both are already known, so there is no per-posting
header, and tf = 1 is a plain ceil(log2 dl)-bit number. A bit offset per 128-posting chunk for
random access. (positions.md has the full design space, including bigram terms for frequent pairs.)

**Expected gain.** 9.11 bits per position on Wikipedia and 6.63 on MS MARCO against Tantivy's 11.13
and 7.10: 18% and 7% off the largest file. Floor 7.90 and 5.52.

**Smallest experiment.** (E6) Size-only over real token positions for three codes (this one, a
per-posting width nibble with packed gaps, 128-position bit-packed blocks) on MS MARCO and a
Wikipedia prefix. Half a day. Kill if it is not at least 10% under Tantivy on Wikipedia.

**Extrapolation.** Bits per position depend on dl and tf only; scale-free.

**Risks.** Computing a posting's offset inside a chunk needs the lengths of the preceding rows
(up to 127 lookups) unless sizes are also sampled or made length-independent. Positions remain about
60% of the index either way, so this does not change the headline size ratio much.

### Idea 6. Order-adaptive chunks, then reordering of large segments

**Mechanism.** Replace uniform 128-posting chunks by variable partitions chosen to minimise size
(PEF-style DP over chunk types Elias-Fano / bitmap / run, or simply switching a term to block
entries when its rows are clustered), so that whatever clustering the row order has is converted
into bits. Only then consider recursive graph bisection for large merged segments.

**Expected gain.** Optimal partitions are 11% smaller than uniform ones on Gov2 and ClueWeb09 in the
PEF paper. Our MS MARCO sample has 1.2 bits per posting of LogGap between corpus order and a shuffle
that EF128 does not touch; the enumerative block form already recovers 0.5 of it. BP: 21% off
Wikipedia docids in the literature, and tighter block bounds (reordering.md).

**Smallest experiment.** Add optimal partitioning and interpolative coding to E1's size-only tool
and run it on corpus order versus shuffled for all three corpora. Kill if it gains less than 5% on
the Stack Exchange sample in corpus order.

**Extrapolation.** Clustering comes from how the host inserts rows; a 150M Stack Exchange load in
post-id order may or may not resemble MS MARCO. Measure LogGap in corpus order versus shuffled on
1M rows of the real dump before investing.

**Risks.** Variable partitions complicate the skip directory; BP costs minutes per million rows and
moves rows away from heap order.

### Things considered and not recommended

- Compacting the existing entry arrays byte-wise (5-byte singles, 2-3 row multis as singles, u32
  lexicon offsets): 3269 to about 2320 MB, 1.4x. Not worth a format version.
- ANS or interpolative coding in the hot path: 5-10% smaller than Elias-Fano for 2x to 4x slower
  queries (3.5).
- Enumerative coding of in-block row sets: 0.25 bit over Elias-Fano.
- Bit-sliced signatures (BitFunnel): 2x to 5x more bits per posting and false positives.
- Per-row length-class lookups to derive bounds without reordering: a 4-bit-per-row array is 75 MB
  at 150M rows and a mid-density term touches every cache line of it, 20x more memory traffic than
  its own postings.
- A word-level compressed suffix array instead of positions: 35-43% of the text, larger than
  positions unless it also replaces stored text (positions.md).

---

## 6. What a hostile reviewer would say

1. "A 3-4x shrink only brings you level with Tantivy." Correct for docids and tf: the floor is 9.3
   bits per posting and Tantivy is at 14.5. The claim that survives is "0.7x to 0.95x of Tantivy
   with exact lengths and a bound per 64 rows instead of per 128 postings, and under half of what
   the two Postgres engines use".
2. "Your size numbers are models and size-only estimates." The entry-count model is exact for
   shuffled orders (0.1%) and 4.5% pessimistic on the real Wikipedia index; the encodings were
   costed bit by bit on real postings but on prefixes of 50K to 400K rows, with no page padding or
   alignment (add 3-5%).
3. "Compressed postings will cost you the speed that is your only result." Not measured. E2 is the
   test and it must be run at accumulator sizes that match 150M rows, and on AVX-512 and Graviton.
4. "Derived bounds need a row order no host wants." Idea 2 does not need it; Idea 3 is optional and
   has to earn its place against the host-order costs.
5. "Positions will be 60% of the index and you save 10-20% there." Yes.
6. "The Tantivy baseline has 7 segments on Wikipedia and is the upstream 0.27 format." Yes; a
   single-segment build and the ParadeDB fork with `.pnorm` and `.bmap` would move its numbers by a
   few percent in opposite directions.

---

## 7. Open questions

1. Walk and seek cost of chunked Elias-Fano and bit-packing against today's flat arrays on M4, and
   the AVX-512 / Graviton4 ratio for the mask tier. Nothing in this note measures speed.
2. How many bound bits pruning actually needs (E3), and whether statically 3-5% looser derived
   bounds change blocks scored.
3. Can the hosts live with a class-partitioned row order (Postgres visibility-map intersection,
   filter pushdown from DuckDB/DataFusion), or should the Postgres host instead address rows by
   ctid as TIN does, which removes the ids map but makes blocks sparser?
4. How clustered is the real 150M Stack Exchange load order, and how much of it does an
   optimal-partition code recover?
5. Position random access without per-row length lookups.
6. Real Stack Exchange statistics (tokens and distinct terms per row, vocabulary growth); my 15 GB /
   30 GB projection rests on a 92K-row cooking.SE sample.
7. The current layout's size on MS MARCO has not been measured since 17 Nov.
8. Mutable-segment format and merge throughput with compressed immutable segments (decode +
   re-encode is a few ns per posting, but the builder is single-threaded today).

---

## 8. Sources

Primary literature (all read):
- Pibiri, Venturini. Techniques for Inverted Index Compression. ACM CSUR 2020. https://dl.acm.org/doi/fullHtml/10.1145/3415148 , https://arxiv.org/abs/1908.10598
- Ottaviano, Venturini. Partitioned Elias-Fano Indexes. SIGIR 2014. https://pages.di.unipi.it/rossano/assets/pdf/papers/SIGIR14.pdf
- Pibiri, Venturini. Clustered Elias-Fano Indexes. TOIS 2017. https://pages.di.unipi.it/pibiri/papers/TOIS17.pdf
- Vigna. Quasi-succinct indices. WSDM 2013. https://arxiv.org/abs/1206.4300 ; slides https://vigna.di.unimi.it/algoweb/EliasFano.pdf
- Pibiri. Fast and Compact Set Intersection through Recursive Universe Partitioning. DCC 2021. https://pages.di.unipi.it/pibiri/papers/DCC21.pdf
- Lemire et al. Roaring Bitmaps: Implementation of an Optimized Software Library. SPE 2018. https://arxiv.org/abs/1709.07821
- Lemire, Boytsov. Decoding billions of integers per second through vectorization. SPE 2015. https://arxiv.org/abs/1209.2137
- Lemire, Kurz, Rupp. Stream VByte. IPL 2018. https://arxiv.org/abs/1709.08990 ; https://lemire.me/blog/2017/10/27/fast-integer-compression-with-stream-vbyte-on-arm-neon/ ; https://github.com/fast-pack/streamvbyte
- Ao, Liu, Wang. Efficient Decoding of Posting Lists with SIMD Instructions. JCIS 2015. https://nbjl.nankai.edu.cn/_upload/article/files/b8/df/788a01c9442a8597ae8379cb37f1/ce5e72e3-1222-4351-a14e-59404a97e63c.pdf
- Lemire. Fast / Faster bitset decoding using Intel AVX-512. 2022. https://lemire.me/blog/2022/05/06/fast-bitset-decoding-using-intel-avx-512/ , https://lemire.me/blog/2022/05/10/faster-bitset-decoding-using-intel-avx-512/
- Velox AVX-512 bit-unpack design. https://github.com/facebookincubator/velox/discussions/4918
- Moffat, Petri. Index Compression Using Byte-Aligned ANS Coding and Two-Dimensional Contexts. WSDM 2018. https://www.cs.ru.nl/~arjen/RSDS2019/RU_RSDS_2019_paper_33.pdf
- Goodwin et al. BitFunnel: Revisiting Signatures for Search. SIGIR 2017. https://dl.acm.org/doi/pdf/10.1145/3077136.3080789
- Mallia, Suel, Tonellotto. Faster Learned Sparse Retrieval with Block-Max Pruning. SIGIR 2024. https://arxiv.org/abs/2405.01117
- Carlson, Xie, He, Yang. Dynamic Superblock Pruning. SIGIR 2025. https://arxiv.org/abs/2504.17045 ; follow-up https://arxiv.org/html/2602.02883
- Nardini, Rizzo, Rulli, Venturini. Compact and Efficient Indexes for Learned Sparse Retrieval. arXiv 2610.12300. https://pages.di.unipi.it/rossano/assets/pdf/papers/ICDE27b.pdf
- Mackenzie, Mallia, Petri, Culpepper, Suel. Compressing Inverted Indexes with Recursive Graph Bisection: A Reproducibility Study. ECIR 2019. https://www.antoniomallia.it/uploads/ECIR19b.pdf
- Kane, Tompa. Distribution by Document Size. LSDS-IR 2014. https://cs.uwaterloo.ca/~fwtompa/.papers/lsdsir2014_final.pdf
- Yan, Ding, Suel. Compressing Term Positions in Web Indexes. SIGIR 2009. https://research.engineering.nyu.edu/~suel/papers/position.pdf
- Catena, Macdonald, Ounis. On Inverted Index Compression for Search Engine Efficiency. ECIR 2014. https://www.dcs.gla.ac.uk/~craigm/publications/catena14compression.pdf
- Mallia et al. Faster Learned Sparse Retrieval with Guided Traversal. SIGIR 2022 (Table 1, MS MARCO index statistics). https://research.engineering.nyu.edu/~suel/papers/fastimpact-sigir22.pdf

Engines:
- Lucene: https://lucene.apache.org/core/10_5_1/core/org/apache/lucene/codecs/lucene104/Lucene104PostingsFormat.html ; https://lucene.apache.org/core/10_4_0/changes/Changes.html ; https://lucene.apache.org/core/corenews.html ; https://lists.apache.org/thread/8tpgtbsoo1s6twoqqczdmyj1w10ch2y2 ; https://github.com/apache/lucene/pull/15160
- Tantivy: https://github.com/quickwit-oss/tantivy/issues/2612 ; https://github.com/quickwit-oss/bitpacking ; local `/Volumes/ExternalData/repos/_ext/tantivy/src/postings/{skip,serializer,term_info,term_bitmaps,term_norms}.rs`, `src/fieldnorm/code.rs`, `src/index/index_meta.rs`, `Cargo.toml`
- PISA: local `/Volumes/ExternalData/repos/_ext/pisa/include/pisa/{global_parameters,wand_data_raw,wand_data_compressed}.hpp`, `codec/`
- ParadeDB: https://www.paradedb.com/blog/opening-a-closed-tin ; https://www.paradedb.com/blog/opening-a-closed-tin-part-2
- PlanetScale: https://planetscale.com/blog/introducing-tin ; https://planetscale.com/blog/anatomy-of-a-postgres-search-engine ; https://planetscale.com/blog/tin-v106
- Anserini MS MARCO v2 index sizes: https://github.com/castorini/anserini/blob/master/docs/experiments-msmarco-v2.md

Local files:
- Kernel: `/Volumes/ExternalData/repos/bitbm25/src/lib.rs` and `git show fe7e5f8:src/lib.rs`, `7d4f0cb`
- Sizes: `/Volumes/ExternalData/repos/open-search-bench/results/*.jsonl`, `data/pw-*.log`, `data/msmarco-*.log`
- Tantivy index files: `/Volumes/ExternalData/repos/open-search-bench/indexes/{paradedb-wikipedia,msmarco-5000000,cooking.stackexchange.com}/tantivy/`
- Oracle databases: `/Volumes/ExternalData/repos/open-search-bench/data/{paradedb-wikipedia,msmarco-5000000}/oracle.duckdb` (tables `df`, `dl`, `docs`, `postings`); `data/cooking.stackexchange.com/corpus.parquet`

---

## Appendix: how the local numbers were produced

All read-only, DuckDB with `memory_limit` 0.75-1.5 GB and 2 threads, each query under 15 s.

- df, term lengths, lengths: `SELECT df, length(term) FROM df`, `SELECT dl FROM dl`.
- tf histogram by density band: `SELECT floor(log2(N / d.df)) band, least(p.tf, 256) tf, count(*)
  FROM postings p JOIN df d USING (term) GROUP BY ALL`.
- density by length bin (for the length-order model): same join grouped by band and
  floor(4 log2 dl).
- position costs: one aggregate over `postings`: sum of ceil(log2 dl) for tf = 1, of
  tf (2 + ceil(log2(dl / tf))) otherwise, and of log2 C(dl, tf) via lgamma.
- front coding: `SELECT term FROM df ORDER BY term`, longest common prefix with the predecessor,
  first term of each block in full, 1 header byte per term, 4 bytes per block.
- binomial model: per distinct df, expected number of blocks with k rows is (N/64) C(64,k) p^k
  (1-p)^(64-k); costs are summed with the per-design bit counts given in section 4.2. Bit-packing
  width is the expected width of the largest of 128 geometric gaps; Elias-Fano is l + 1 + 1/(d 2^l)
  bits per element at density d with l = floor(log2(1/d)).
- size-only encoders on real postings: tokenise a corpus prefix (`body` is already normalised,
  split on spaces), build (term, row, tf), apply a row permutation, sort by (term, row) and count
  bits: Elias-Fano per chunk of 128 as n l + n + floor(span / 2^l) + 64 with l = floor(log2(span /
  n)); lists shorter than 128 as min(Elias-Fano over [0, N) + 16, n ceil(log2 N) + 8); dense terms
  as (64 + 4) bits per block; block entries as Elias-Fano over block ids plus 8 / 14 / 5 + 6k / 66
  bits for k = 1 / 2 / 3..10 / more rows; tf as 1 + 4 [tf > 1] + 24 [tf > 16].
- bound looseness: for every (term, block) entry, exact = max over its rows of tf (k1 + 1) / (tf +
  k1 (1 - b + b dl / avgdl)); derived = the same formula at (max tf of the entry, min length of the
  block or of the entry's rows).
- Peak memory of the largest run (MS MARCO 400K prefix) was 4.7 GB for under a minute; do not run
  larger prefixes that way on this machine. The proper tool is E1, inside the kernel.
