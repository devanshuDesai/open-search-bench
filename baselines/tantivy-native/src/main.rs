//! Tantivy as its authors benchmark it: called from Rust, top-k through `TopDocs` (which prunes with
//! block-max WAND) and counts through `Count`. tantivy-py wraps every search in a `MultiCollector`,
//! which scores every match, so the Python adapter measures an exhaustive scan, not Tantivy's top-k.
//!
//!   tantivy-lab build <corpus.txt> <docs> <index dir> [segments]   one normalized doc per line; default 1 segment
//!   tantivy-lab bench <index dir> <queries.tsv> [reps]             same query file and report as bitbm25's lab
//!
//! Timings are per query, best of `reps` passes; instructions and cycles per query are from one pass.

use std::io::{BufRead, BufReader};
use std::time::Instant;

use tantivy::collector::{Count, TopDocs};
use tantivy::query::{BooleanQuery, Occur, PhraseQuery, Query, TermQuery};
use tantivy::schema::{Field, IndexRecordOption, Schema, TextFieldIndexing, TextOptions};
use tantivy::tokenizer::{TextAnalyzer, WhitespaceTokenizer};
use tantivy::{doc, Index, Term};

fn schema() -> (Schema, Field) {
    let mut sb = Schema::builder();
    let indexing = TextFieldIndexing::default().set_tokenizer("ws").set_index_option(IndexRecordOption::WithFreqsAndPositions);
    let body = sb.add_text_field("body", TextOptions::default().set_indexing_options(indexing));
    (sb.build(), body)
}

fn main() -> tantivy::Result<()> {
    let args: Vec<String> = std::env::args().collect();
    let ws = || TextAnalyzer::builder(WhitespaceTokenizer::default()).build();
    match args.get(1).map(String::as_str) {
        Some("build") => {
            let (limit, t0) = (args[3].parse::<usize>().unwrap(), Instant::now());
            let segments = args.get(5).map_or(1, |s| s.parse::<usize>().unwrap());
            let (schema, body) = schema();
            std::fs::create_dir_all(&args[4])?;
            let index = Index::create_in_dir(&args[4], schema)?;
            index.tokenizers().register("ws", ws());
            let mut writer = index.writer(1_000_000_000)?;
            if segments == 1 {
                // no merges behind our back: the one below takes every segment
                writer.set_merge_policy(Box::new(tantivy::merge_policy::NoMergePolicy));
            }
            for line in BufReader::with_capacity(1 << 20, std::fs::File::open(&args[2])?).lines().take(limit) {
                writer.add_document(doc!(body => line?))?;
            }
            writer.commit()?;
            let added = t0.elapsed().as_secs_f64();
            if segments == 1 {
                let ids = index.searchable_segment_ids()?;
                if ids.len() > 1 {
                    writer.merge(&ids).wait()?;
                }
            }
            writer.wait_merging_threads()?;
            let bytes: u64 = std::fs::read_dir(&args[4])?.map(|e| e.unwrap().metadata().unwrap().len()).sum();
            let n = index.reader()?.searcher().segment_readers().len();
            println!("{limit} docs  add {added:.1}s  total {:.1}s  {:.1} MB  {n} segments", t0.elapsed().as_secs_f64(), bytes as f64 / 1e6);
        }
        Some("bench") => {
            let index = Index::open_in_dir(&args[2])?;
            index.tokenizers().register("ws", ws());
            let body = index.schema().get_field("body")?;
            let searcher = index.reader()?.searcher();
            let reps = args.get(4).map_or(5, |r| r.parse().unwrap());
            let k = std::env::var("K").ok().and_then(|k| k.parse().ok()).unwrap_or(10);
            let term = |w: &str| Term::from_field_text(body, w);
            let mut sets: Vec<(String, Vec<Box<dyn Query>>)> = Vec::new();
            for line in std::fs::read_to_string(&args[3])?.lines() {
                let (kind, terms) = line.split_once('\t').unwrap();
                let words: Vec<&str> = terms.split(' ').collect();
                let kinds: &[(&str, u8)] = match kind {
                    "or" => &[("or", 0)],
                    "and" => &[("and", 1)],
                    "phrase" => &[("phrase", 2)],
                    "span" => &[("span-or", 0), ("span-and", 1), ("span-phr", 2)],
                    _ => &[],
                };
                for &(name, how) in kinds {
                    let mut uniq = words.clone();
                    uniq.sort_unstable();
                    uniq.dedup();
                    // One word is a TermQuery, as Tantivy's own QueryParser makes it: a one-clause
                    // BooleanQuery would count by iterating postings instead of reading df.
                    let boolean = |occur: Occur, ws: &[&str]| -> Box<dyn Query> {
                        let leaf = |w: &&str| Box::new(TermQuery::new(term(w), IndexRecordOption::WithFreqs)) as Box<dyn Query>;
                        match ws {
                            [w] => leaf(w),
                            _ => Box::new(BooleanQuery::new(ws.iter().map(|w| (occur, leaf(w))).collect())),
                        }
                    };
                    let q: Box<dyn Query> = match how {
                        2 if words.len() > 1 => Box::new(PhraseQuery::new(words.iter().map(|w| term(w)).collect())),
                        2 => Box::new(TermQuery::new(term(words[0]), IndexRecordOption::WithFreqs)),
                        1 => boolean(Occur::Must, &uniq),
                        _ => boolean(Occur::Should, &uniq),
                    };
                    match sets.iter_mut().find(|(n, _)| n == name) {
                        Some((_, qs)) => qs.push(q),
                        None => sets.push((name.to_string(), vec![q])),
                    }
                }
            }
            println!("{} rows in {} segments, top {k}, {} reps; ms per query, best of reps; instructions and cycles per query (thousands), one pass",
                searcher.num_docs(), searcher.segment_readers().len(), reps);
            println!("{:<10} {:<6} {:>5} {:>9} {:>8} {:>8} {:>8} {:>8} {:>9} {:>9}", "kind", "mode", "n", "qps", "mean", "p50", "p95", "p99", "k-instr", "k-cycles");
            for (name, qs) in &sets {
                for mode in ["top", "count"] {
                    let mut best = vec![f64::INFINITY; qs.len()];
                    let (mut instr, mut cycles) = (u64::MAX, u64::MAX);
                    for _ in 0..reps {
                        let before = usage();
                        for (q, b) in qs.iter().zip(&mut best) {
                            let t0 = Instant::now();
                            if mode == "top" {
                                std::hint::black_box(searcher.search(q, &TopDocs::with_limit(k).order_by_score())?);
                            } else {
                                std::hint::black_box(searcher.search(q, &Count)?);
                            }
                            *b = b.min(t0.elapsed().as_secs_f64() * 1e3);
                        }
                        let after = usage();
                        (instr, cycles) = (instr.min(after.0 - before.0), cycles.min(after.1 - before.1));
                    }
                    if let Ok(path) = std::env::var("DUMP") {
                        // per-query best times, to compare engines query by query
                        let lines: String = best.iter().enumerate().map(|(i, ms)| format!("{name}\t{mode}\t{i}\t{ms:.4}\n")).collect();
                        std::io::Write::write_all(&mut std::fs::OpenOptions::new().create(true).append(true).open(path)?, lines.as_bytes())?;
                    }
                    let (total, n) = (best.iter().sum::<f64>(), qs.len() as f64);
                    best.sort_by(f64::total_cmp);
                    let pct = |p: f64| best[((best.len() - 1) as f64 * p) as usize];
                    println!("{:<10} {:<6} {:>5} {:>9.1} {:>8.3} {:>8.3} {:>8.3} {:>8.3} {:>9.0} {:>9.0}", name, mode, qs.len(),
                        n / total * 1e3, total / n, pct(0.5), pct(0.95), pct(0.99), instr as f64 / n / 1e3, cycles as f64 / n / 1e3);
                }
            }
        }
        _ => eprintln!("usage: tantivy-lab build|bench ... (see the file header)"),
    }
    Ok(())
}

/// (instructions retired, cycles) of this process so far.
#[cfg(target_os = "macos")]
fn usage() -> (u64, u64) {
    extern "C" {
        fn proc_pid_rusage(pid: i32, flavor: i32, buffer: *mut u64) -> i32;
        fn getpid() -> i32;
    }
    // struct rusage_info_v4: a 16-byte uuid, then u64 fields; flavor 4. Indices from <sys/resource.h>.
    let mut info = [0u64; 64];
    // SAFETY: the buffer is larger than the struct the call fills.
    if unsafe { proc_pid_rusage(getpid(), 4, info.as_mut_ptr()) } != 0 {
        return (0, 0);
    }
    (info[31], info[32])
}

#[cfg(not(target_os = "macos"))]
fn usage() -> (u64, u64) {
    (0, 0)
}
