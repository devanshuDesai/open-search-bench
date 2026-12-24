//! A compiled client for Qdrant: N threads, each with its own runtime and gRPC channel, run the same
//! query set at once. Every request is built before the clock.
//!
//!   qclient URL COLLECTION QUERIES_F32 DIM NQ CLIENTS EF OVERSAMPLING KEEP OUT_IDS
//!
//! EF 0: Qdrant's default; EF -1: exact search. OVERSAMPLING 0: no rescoring. KEEP 0: no filter; else the
//! filter `m<KEEP> = 7` (an integer payload match, as qdrantbench.py sends; one point in KEEP passes). KEEP k1000:
//! the same with the text value "7", for a collection set up for tenants (a keyword index with `is_tenant`).
//! Each thread runs 10 queries untimed, then all start together and each runs the NQ queries once. Prints
//!   queries=... wall_s=... qps=... cli_cpu_ms=... ms_median=... ms_p95=...
//! OUT_IDS ("-" for none) gets the ids of thread 0, one query a line. With SRV_PID set (Qdrant's pid), also
//! srv_cpu_ms: the server's CPU a query over the timed part, from /proc (as pgclient.c reads it).
use qdrant_client::qdrant::{
    point_id::PointIdOptions, Condition, Filter, QuantizationSearchParamsBuilder, Query, QueryPointsBuilder, SearchParamsBuilder,
};
use qdrant_client::Qdrant;
use std::io::Write;
use std::sync::{Arc, Barrier};
use std::time::Instant;

fn cpu_s() -> f64 {
    // SAFETY: getrusage fills the struct it is given.
    let mut u: libc::rusage = unsafe { std::mem::zeroed() };
    unsafe { libc::getrusage(libc::RUSAGE_SELF, &mut u) };
    let t = |v: libc::timeval| v.tv_sec as f64 + v.tv_usec as f64 * 1e-6;
    t(u.ru_utime) + t(u.ru_stime)
}

/// utime + stime + cutime + cstime of PID, plus utime + stime of its live children, in seconds.
fn srv_cpu(pm: i64) -> f64 {
    let hz = unsafe { libc::sysconf(libc::_SC_CLK_TCK) } as f64;
    let stat = |pid: &str| -> Option<(i64, [f64; 4])> {
        let s = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        let v: Vec<i64> = s[s.rfind(')')? + 2..].split(' ').map(|x| x.parse().unwrap_or(0)).collect();
        Some((v[1], [v[11] as f64 / hz, v[12] as f64 / hz, v[13] as f64 / hz, v[14] as f64 / hz]))
    };
    let Some((_, t)) = stat(&pm.to_string()) else { return -1.0 };
    let mut sum = t.iter().sum::<f64>();
    for e in std::fs::read_dir("/proc").unwrap().flatten() {
        let name = e.file_name().into_string().unwrap_or_default();
        if name.bytes().all(|b| b.is_ascii_digit()) {
            if let Some((pp, t)) = stat(&name) {
                if pp == pm {
                    sum += t[0] + t[1];
                }
            }
        }
    }
    sum
}

fn main() {
    let a: Vec<String> = std::env::args().collect();
    if a.len() != 11 {
        eprintln!("usage: qclient URL COLLECTION QUERIES_F32 DIM NQ CLIENTS EF OVERSAMPLING KEEP OUT_IDS");
        std::process::exit(2);
    }
    let (url, coll) = (a[1].clone(), a[2].clone());
    let (dim, nq, clients): (usize, usize, usize) = (a[4].parse().unwrap(), a[5].parse().unwrap(), a[6].parse().unwrap());
    let (ef, os): (i64, f64) = (a[7].parse().unwrap(), a[8].parse().unwrap());
    let keyword = a[9].starts_with('k');
    let keep: u64 = a[9].trim_start_matches('k').parse().unwrap();
    let out_ids = (a[10] != "-").then(|| a[10].clone());
    let raw = std::fs::read(&a[3]).expect("queries file");
    assert!(raw.len() >= nq * dim * 4, "short queries file");
    let qs: Arc<Vec<Vec<f32>>> = Arc::new(
        (0..nq).map(|q| (0..dim).map(|j| f32::from_le_bytes(raw[(q * dim + j) * 4..(q * dim + j) * 4 + 4].try_into().unwrap())).collect()).collect(),
    );
    let ready = Arc::new(Barrier::new(clients + 1));
    let done = Arc::new(Barrier::new(clients + 1));
    let pm: i64 = std::env::var("SRV_PID").ok().and_then(|v| v.parse().ok()).unwrap_or(0);
    let mut handles = Vec::new();
    for me in 0..clients {
        let (url, coll, qs, ready, done, out_ids) = (url.clone(), coll.clone(), qs.clone(), ready.clone(), done.clone(), out_ids.clone());
        handles.push(std::thread::spawn(move || {
            let rt = tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap();
            rt.block_on(async move {
                let client = Qdrant::from_url(&url).build().expect("client");
                let reqs: Vec<_> = qs
                    .iter()
                    .map(|v| {
                        let mut p = SearchParamsBuilder::default();
                        if ef > 0 {
                            p = p.hnsw_ef(ef as u64);
                        }
                        if ef < 0 {
                            p = p.exact(true);
                        }
                        if os > 0.0 {
                            p = p.quantization(QuantizationSearchParamsBuilder::default().rescore(true).oversampling(os));
                        }
                        let mut b = QueryPointsBuilder::new(coll.clone()).query(Query::new_nearest(v.clone())).limit(10).params(p).with_payload(false);
                        if keep > 0 {
                            let field = format!("m{keep}");
                            b = b.filter(Filter::must([if keyword { Condition::matches(field, "7".to_string()) } else { Condition::matches(field, 7i64) }]));
                        }
                        b.build()
                    })
                    .collect();
                for r in reqs.iter().take(10) {
                    client.query(r.clone()).await.expect("query");
                }
                ready.wait();
                let mut lat = Vec::with_capacity(reqs.len());
                let mut ids = Vec::new();
                let t0 = Instant::now();
                for r in &reqs {
                    let s = Instant::now();
                    // (the clone of a prepared request is part of each call in the high-level client too)
                    let got = client.query(r.clone()).await.expect("query");
                    lat.push(s.elapsed().as_secs_f64());
                    if me == 0 && out_ids.is_some() {
                        ids.push(
                            got.result
                                .iter()
                                .map(|p| match p.id.as_ref().and_then(|i| i.point_id_options.clone()) {
                                    Some(PointIdOptions::Num(n)) => n.to_string(),
                                    Some(PointIdOptions::Uuid(u)) => u,
                                    None => "?".into(),
                                })
                                .collect::<Vec<_>>()
                                .join(" "),
                        );
                    }
                }
                let t1 = Instant::now();
                done.wait();
                if let Some(path) = out_ids.filter(|_| me == 0) {
                    let mut f = std::fs::File::create(path).unwrap();
                    for l in &ids {
                        writeln!(f, "{l}").unwrap();
                    }
                }
                (t0, t1, lat)
            })
        }));
    }
    ready.wait();
    let c0 = cpu_s();
    let s0 = if pm > 0 { srv_cpu(pm) } else { 0.0 };
    done.wait();
    let s1 = if pm > 0 { srv_cpu(pm) } else { 0.0 };
    let c1 = cpu_s();
    let res: Vec<_> = handles.into_iter().map(|h| h.join().unwrap()).collect();
    let t0 = res.iter().map(|r| r.0).min().unwrap();
    let t1 = res.iter().map(|r| r.1).max().unwrap();
    let mut lat: Vec<f64> = res.into_iter().flat_map(|r| r.2).collect();
    lat.sort_by(|x, y| x.partial_cmp(y).unwrap());
    let all = lat.len();
    let wall = (t1 - t0).as_secs_f64();
    println!(
        "queries={all} wall_s={wall:.3} qps={:.0} cli_cpu_ms={:.4} srv_cpu_ms={:.4} ms_median={:.3} ms_p95={:.3}",
        all as f64 / wall,
        (c1 - c0) * 1e3 / all as f64,
        if pm > 0 { (s1 - s0) * 1e3 / all as f64 } else { -1.0 },
        lat[all / 2] * 1e3,
        lat[(all as f64 * 0.95) as usize] * 1e3
    );
}
