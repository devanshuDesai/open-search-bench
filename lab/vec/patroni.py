"""pg_calipers under Patroni, the HA manager most self-hosted Postgres clusters run on (round 22, objections 1 and 9:
"show it in a reference HA deployment"; "time a failback").

One etcd member and two Patroni nodes on loopback (synchronous_mode on, use_pg_rewind on, replication slots),
each Postgres from $VECBENCH_PG with pg_calipers in shared_preload_libraries and calipers.preload = on. Cohere 100k in a
table with a calipers index, made on the first leader; Patroni makes the replica (pg_basebackup). Then four events,
each with two writers (inserts, updates and deletes, one a transaction, 25 a second each, a fold every 3 s and a
VACUUM every 10 s, as multinode.py's), an exactness checker on the leader and one on the replica (multinode.py's
checks: in one snapshot, an index scan's ten distances equal a sequential scan's), and a client that runs the
nearest-10 query every 50 ms through a libpq multi-host connection string (target_session_attrs=read-write), as an
application would:

  switchover   patronictl switchover from the leader to the replica (planned)
  lose         the leader's machine is lost: its Patroni and its postmaster are killed (SIGKILL); Patroni promotes
               the replica once the leader key expires (ttl 20 s, the least Patroni accepts)
  rejoin       the lost node's Patroni starts again: it finds its timeline diverged, runs pg_rewind, and follows
  failback     patronictl switchover back to the rewound node

After each: the new leader's rows are checked row by row against the writers' logs (multinode.py's rows_check: an
acknowledged commit lost fails it), its answers for 100 queries against a sequential scan, and the node that left
is checked once it follows again (same rows as the leader, exact answers, and how long until its index planned).
The client's longest gap between answers, and the writers', are logged. Results go to the log as `patroni` rows.

Usage: python -I lab/vec/patroni.py [setup switchover lose rejoin failback clean]   (default: all of them, in order)
"""
import json, os, re, signal, subprocess, sys, time, urllib.request
from pathlib import Path

os.environ.setdefault("MULTINODE_DIR", "/root/vecbench/patroni")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np
import psycopg

from common import Dataset, log
import multinode as M
import ops
from ops import AS, BIN, SPAWN, own, pg

DIR = M.DIR
ETCD = Path(os.environ.get("ETCD_BIN", "/root/vecbench/etcd-dl/etcd-v3.5.17-linux-amd64/etcd"))
PATRONI = Path(os.environ.get("PATRONI_BIN", "/root/vecbench/patroni-venv/bin/patroni"))
PATRONICTL = PATRONI.with_name("patronictl")
# name -> (data directory, Postgres port, REST port); each node also has a loopback address of its own (Patroni will not
# advertise 127.0.0.1), where Postgres listens beside 127.0.0.1 and the REST API listens
NODES = {"p1": (DIR / "p1", 29101, 8101), "p2": (DIR / "p2", 29102, 8102)}
ADDR = {"p1": "127.0.0.11", "p2": "127.0.0.12"}
NAMES = list(NODES)
RW = "host=127.0.0.1,127.0.0.1 port=29101,29102 user=bench dbname=postgres connect_timeout=2 target_session_attrs=read-write"
RO = "host=127.0.0.1,127.0.0.1 port=29101,29102 user=bench dbname=postgres connect_timeout=2 target_session_attrs=prefer-standby"
CLEAN_ENV = {k: v for k, v in os.environ.items() if not re.match(r"(?i)^(https?|no|all)_proxy$", k)}
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LABEL = os.environ.get("RUN_LABEL", "")
results = []
PROCS = {}
PHASE = [10]


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def record(test, ok, **fields):
    results.append((test, ok))
    log("patroni", M.DS, test=test, result="pass" if ok else "FAIL", build=LABEL or "pg-sb", **fields)


def ci(name):
    return M.ci(NODES[name][1])


def node(name):
    return (NODES[name][0], NODES[name][1])


def rest(name, path):
    try:
        with OPENER.open(f"http://{ADDR[name]}:{NODES[name][2]}{path}", timeout=2) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except Exception:
        return None, {}


def leader():
    for n in NAMES:
        if rest(n, "/primary")[0] == 200:
            return n
    return None


def wait_for(pred, timeout, step=0.1):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return time.time() - t0
        time.sleep(step)
    return None


def config(name):
    d, port, rport = NODES[name]
    a = ADDR[name]
    return f"""scope: calipers
namespace: /service/
name: {name}
restapi:
  listen: {a}:{rport}
  connect_address: {a}:{rport}
etcd3:
  hosts: 127.0.0.1:2379
bootstrap:
  dcs:
    ttl: 20
    loop_wait: 2
    retry_timeout: 5
    maximum_lag_on_failover: 1048576
    synchronous_mode: true
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        wal_level: replica
        hot_standby: 'on'
        hot_standby_feedback: 'on'
        wal_log_hints: 'on'
        max_wal_senders: 8
        max_replication_slots: 8
        wal_keep_size: 256MB
        max_wal_size: 256MB
        max_worker_processes: 16
        max_connections: 60
        shared_preload_libraries: pg_calipers
        calipers.preload: 'on'
  initdb:
  - data-checksums
  - encoding: UTF8
postgresql:
  listen: {a},127.0.0.1:{port}
  connect_address: {a}:{port}
  data_dir: {d}
  bin_dir: {BIN}
  pgpass: {DIR}/pgpass-{name}
  authentication:
    superuser: {{username: bench, password: bench}}
    replication: {{username: bench, password: bench}}
    rewind: {{username: bench, password: bench}}
  parameters:
    unix_socket_directories: ''
    shared_buffers: 128MB
    maintenance_work_mem: 256MB
    jit: 'off'
    fsync: 'on'
    logging_collector: 'on'
    log_directory: log
    log_filename: postgresql.log
    log_line_prefix: '%m [%p] %b '
  pg_hba:
  - host all all 127.0.0.0/8 trust
  - host replication all 127.0.0.0/8 trust
log:
  dir: {DIR}/log-{name}
  level: INFO
tags:
  nofailover: false
  noloadbalance: false
  clonefrom: false
  nosync: false
"""


def start_etcd():
    d = DIR / "etcd"
    d.mkdir(parents=True, exist_ok=True)
    PROCS["etcd"] = subprocess.Popen(
        [str(ETCD), "--name", "e1", "--data-dir", str(d), "--listen-client-urls", "http://127.0.0.1:2379",
         "--advertise-client-urls", "http://127.0.0.1:2379", "--listen-peer-urls", "http://127.0.0.1:2380",
         "--initial-advertise-peer-urls", "http://127.0.0.1:2380", "--initial-cluster", "e1=http://127.0.0.1:2380",
         "--log-level", "warn"], stdout=open(DIR / "etcd.log", "a"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True, env=CLEAN_ENV)

    def healthy():
        try:
            with OPENER.open("http://127.0.0.1:2379/health", timeout=1) as r:
                return json.loads(r.read()).get("health") == "true"
        except Exception:
            return False
    if wait_for(healthy, 60, 0.3) is None:
        sys.exit("etcd did not become healthy: " + (DIR / "etcd.log").read_text()[-2000:])


def start_patroni(name):
    cfg = DIR / f"{name}.yml"
    cfg.write_text(config(name))
    own(cfg)
    logdir = DIR / f"log-{name}"
    logdir.mkdir(exist_ok=True)
    own(logdir)
    PROCS[name] = subprocess.Popen(AS + [str(PATRONI), str(cfg)], stdout=open(DIR / f"patroni-{name}.out", "a"),
                                   stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, env=CLEAN_ENV)


def patroni_pid(name):
    r = subprocess.run(["pgrep", "-f", f"{PATRONI} {DIR / (name + '.yml')}"], capture_output=True, text=True)
    pids = [int(x) for x in r.stdout.split()]
    # (runuser's own process matches too: the Patroni process is the one whose parent is runuser)
    own_pids = [p for p in pids if Path(f"/proc/{p}/comm").exists() and Path(f"/proc/{p}/comm").read_text().strip() != "runuser"]
    return own_pids


def postmaster_pid(name):
    p = NODES[name][0] / "postmaster.pid"
    try:
        return int(p.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def patronictl(name, *args):
    r = subprocess.run([str(PATRONICTL), "-c", str(DIR / f"{name}.yml"), *args], capture_output=True, text=True, env=CLEAN_ENV)
    return r.returncode, (r.stdout + r.stderr).strip()


def server_log(name, since=0):
    p = NODES[name][0] / "log" / "postgresql.log"
    if not p.exists():
        return [], 0
    with open(p, errors="replace") as f:
        f.seek(since)
        text = f.read()
    return [l for l in text.splitlines() if re.search(r"calipers|\b(ERROR|FATAL|PANIC|WARNING)\b|terminated by signal", l)], since + len(text.encode())


def log_size(name):
    p = NODES[name][0] / "log" / "postgresql.log"
    return p.stat().st_size if p.exists() else 0


def patroni_lines(name, pat):
    p = DIR / f"patroni-{name}.out"
    return [l for l in p.read_text(errors="replace").splitlines() if re.search(pat, l)] if p.exists() else []


# ---------------------------------------------------------------- a client as an application would run one

def pinger(seconds, out, stop_evt):
    """The nearest-10 query every 50 ms through the multi-host connection string: the time of each answer (epoch
    seconds), its milliseconds and the port that gave it, and each error."""
    ds = Dataset(M.DS)
    t0, c, got, errs = time.time(), None, [], []
    i = 0
    while time.time() - t0 < seconds and not stop_evt.is_set():
        try:
            if c is None:
                c = psycopg.connect(RW, autocommit=True, prepare_threshold=None)
            q = M.lit(ds.queries[i % ds.nq])
            s = time.time()
            port = c.execute(f"SELECT inet_server_port(), (SELECT count(*) FROM (SELECT id FROM {M.T} ORDER BY embedding <=> {q} LIMIT 10) x)").fetchone()[0]
            got.append((s, (time.time() - s) * 1000, port))
        except psycopg.Error as e:
            errs.append((time.time(), str(e).splitlines()[0][:120]))
            try:
                if c is not None:
                    c.close()
            except Exception:
                pass
            c = None
        i += 1
        time.sleep(0.05)
    out.put(dict(got=got, errors=errs))


def longest_gap(times, start, end):
    t = sorted([x for x in times if start <= x <= end])
    if not t:
        return end - start
    edges = [t[0] - start] + list(np.diff(t)) + [end - t[-1]]
    return float(max(edges))


# ---------------------------------------------------------------- setup

def t_setup(ds):
    t_clean(ds, keep_dir=False)
    DIR.mkdir(parents=True, exist_ok=True)
    own(DIR)
    start_etcd()
    say("etcd up; starting p1")
    start_patroni("p1")
    took = wait_for(lambda: leader() == "p1", 180, 0.5)
    if took is None:
        sys.exit("p1 did not become the leader:\n" + "\n".join((DIR / "patroni-p1.out").read_text(errors="replace").splitlines()[-30:]))
    with M.connect(ci("p1")) as c:
        c.execute("CREATE EXTENSION vector")
        c.execute("CREATE EXTENSION pg_calipers")
    build = M.load(node("p1"), ds)
    say(f"p1 leader after {took:.1f} s; table and index made (build {build:.1f} s); starting p2")
    t0 = time.time()
    start_patroni("p2")
    rep = wait_for(lambda: rest("p2", "/replica")[0] == 200, 900, 0.5)
    sync = wait_for(lambda: rest("p2", "/sync")[0] == 200, 300, 0.5)
    replica_s = time.time() - t0
    lag = M.wait_replay(ci("p2"), M.current_lsn(ci("p1")))
    ex = M.exact_on(ci("p2"), ds.queries[:20], wait_index=300)
    files = M.cache_files(NODES["p2"][0])
    say(f"p2 replica after {replica_s:.1f} s (sync after {sync}); exact {ex[:2] if ex else None} (index after {ex[3] if ex else None} s); files {files}")
    ok = rep is not None and sync is not None and ex is not None and ex[1] == 0
    record("setup", ok, build_s=f"{build:.1f}", replica_s=f"{replica_s:.1f}", replica_exact_checked=ex[0] if ex else "no index",
           replica_exact_mismatched=ex[1] if ex else "", replica_index_wait_s=f"{ex[3]:.1f}" if ex else "", replica_cache_files=len(files))
    return ok


# ---------------------------------------------------------------- one event under writers, checkers and a client

def under_load(ds, label, act, settle=30):
    """Writers, checkers and a client for 20 s; then `act()`, which returns (the node expected to lead, details);
    the main process points the writers at the new leader once its REST API says it leads; `settle` seconds later
    everything stops and the new leader is checked."""
    was = leader()
    if was is None:
        sys.exit(f"[{label}] no leader before the event")
    PHASE[0] += 1
    cur = SPAWN.Value("i", NAMES.index(was))
    targets = [ci(n) for n in NAMES]
    initial = M.snapshot_log(ci(was))
    total = 20 + 120 + settle
    ps, paths, stop_evt = M.run_writers(targets, cur, 2, 25, total, f"pat-{label}", sync="on", maint=(3.0, 10.0), phase=PHASE[0])
    q = SPAWN.Queue()
    ck = [SPAWN.Process(target=M.checker, args=(conn, total, seed, q, stop_evt)) for conn, seed in ((RW, 11), (RO, 12))]
    pq = SPAWN.Queue()
    pp = SPAWN.Process(target=pinger, args=(total, pq, stop_evt))
    for p in ck + [pp]:
        p.start()
    M.PROCS.extend(ck + [pp])
    t_begin = time.time()
    time.sleep(20)
    t_act = time.time() - t_begin
    pos = {n: log_size(n) for n in NAMES}
    want, detail = act(was)
    took = wait_for(lambda: leader() == want, 120, 0.05)
    t_led = time.time() - t_begin
    xmax_new = None
    if took is not None:
        for _ in range(100):
            try:
                with M.connect(ci(want)) as c:
                    xmax_new = int(c.execute("SELECT pg_snapshot_xmax(pg_current_snapshot())::text::bigint").fetchone()[0])
                break
            except psycopg.Error:
                time.sleep(0.05)
        cur.value = NAMES.index(want)
    say(f"[{label}] {detail}; {want} leads {took if took is None else round(took, 1)} s after the act")
    time.sleep(settle)
    stop_evt.set()
    for p in ps + ck + [pp]:
        p.join(timeout=60)
    st = [q.get(timeout=10) for _ in ck]
    pg_ = pq.get(timeout=10)
    logs = [M.load_log(p) for p in paths]
    old_i, new_i = NAMES.index(was), NAMES.index(want)
    nc = ci(want)
    old_x = sorted({int(x) for L in logs for x, nd in zip(L["xids"], L["nodes"]) if nd == old_i})
    st_old = M.xact_status(nc, [x for x in old_x if xmax_new is not None and x < xmax_new]) if old_i != new_i else {}
    new_x = sorted({int(x) for L in logs for x, nd in zip(L["xids"], L["nodes"]) if nd == new_i})
    st_new = M.xact_status(nc, new_x)
    coms, acked_lost, noop_lost, unsure, unsure_committed = [], 0, 0, 0, 0
    for L in logs:
        com = np.array([(st_old.get(int(x)) == "committed" if (xmax_new is not None and x < xmax_new) else False) if nd == old_i
                        else st_new.get(int(x)) == "committed" for x, nd in zip(L["xids"], L["nodes"])], dtype=bool)
        noop = L["hits"] == 0
        acked_lost += int((L["acked"] & ~com & ~noop).sum())
        noop_lost += int((L["acked"] & ~com & noop).sum())
        unsure += int((~L["acked"]).sum())
        unsure_committed += int((~L["acked"] & com).sum())
        coms.append(com)
    rc = M.rows_check(ds, nc, logs, coms, initial)
    ex = M.exact_on(nc, ds.queries[:100])
    acks = [float(t) for L in logs for t, a in zip(L["ts"], L["acked"]) if a]
    write_gap = longest_gap(acks, t_act - 5, t_led + settle - 5)
    answers = [g[0] - t_begin for g in pg_["got"]]
    query_gap = longest_gap(answers, t_act - 5, t_led + settle - 5)
    after = [g for g in pg_["got"] if g[0] - t_begin > t_led]
    first_ms = [round(g[1], 1) for g in after[:5]]
    slow_after = sum(1 for g in after if g[1] > 50)
    lines = {n: server_log(n, pos[n])[0] for n in NAMES}
    worry = {n: M.interesting(l) for n, l in lines.items()}
    werr = [e for L in logs for e in L["errors"]]
    say(f"[{label}] transactions {sum(len(L['xids']) for L in logs)}; acked lost {acked_lost} (no-ops {noop_lost}); unsure {unsure} "
        f"({unsure_committed} committed); rows {rc}; exact on {want} {ex[:2] if ex else None}; longest gap: writes {write_gap:.1f} s, "
        f"queries {query_gap:.1f} s; first answers after it led (ms) {first_ms}; answers over 50 ms after {slow_after}; "
        f"checkers {[(s['checked'], s['bad'], s['noindex'], s['errors']) for s in st]}; client errors {len(pg_['errors'])}\n"
        f"    writer errors ({sum(int(L['nerrors']) for L in logs)}): {werr[:4]}\n    log lines of note: {worry}")
    for n in NAMES:
        for l in lines[n][-8:]:
            say(f"    {n}: {l[:220]}")
    ok = (took is not None and acked_lost == 0 and not (rc["missing"] or rc["extra"] or rc["changed_vectors"] or rc["model_mismatch"])
          and ex is not None and ex[1] == 0 and all(s["bad"] == 0 for s in st))
    record(label, ok, leader_before=was, leader_after=want, lead_s=f"{took:.1f}" if took is not None else "never",
           transactions=sum(len(L["xids"]) for L in logs), acked_lost=acked_lost, acked_noop_not_replicated=noop_lost, unsure=unsure,
           unsure_committed=unsure_committed, **rc, exact_checked=ex[0] if ex else "no index", exact_mismatched=ex[1] if ex else "",
           exact_wait_s=f"{ex[3]:.1f}" if ex else "", write_gap_s=f"{write_gap:.1f}", query_gap_s=f"{query_gap:.1f}",
           first_answers_ms="/".join(map(str, first_ms)), answers_over_50ms_after=slow_after,
           leader_checks=st[0]["checked"], leader_bad=st[0]["bad"], replica_checks=st[1]["checked"], replica_bad=st[1]["bad"],
           client_errors=len(pg_["errors"]), writer_errors=len(werr), detail=detail[:120])
    return ok, want


def follows(ds, name, label, timeout=600):
    """Once `name` follows the leader again: same rows as the leader, exact answers, and how long its index took."""
    t0 = time.time()
    rep = wait_for(lambda: rest(name, "/replica")[0] == 200, timeout, 0.5)
    L = leader()
    if rep is None or L is None:
        record(f"{label}_follows", False, error=f"{name} did not follow (replica {rep}, leader {L})")
        return False
    lag = M.wait_replay(ci(name), M.current_lsn(ci(L)))
    same, n_a, n_b = M.same_rows(ci(name), ci(L))
    ex = M.exact_on(ci(name), ds.queries[:50], wait_index=600)
    files = M.cache_files(NODES[name][0])
    say(f"[{label}] {name} follows {L} after {rep:.1f} s (caught up in {lag}); same rows {same} ({n_a}/{n_b}); exact {ex[:2] if ex else None}, "
        f"index after {ex[3] if ex else None} s; files {files}")
    ok = same and ex is not None and ex[1] == 0
    record(f"{label}_follows", ok, node=name, follows_s=f"{rep:.1f}", same_rows=same, rows=n_a, exact_checked=ex[0] if ex else "no index",
           exact_mismatched=ex[1] if ex else "", index_wait_s=f"{ex[3]:.1f}" if ex else "", cache_files=len(files))
    return ok


def other(name):
    return [n for n in NAMES if n != name][0]


def t_switchover(ds, label="switchover"):
    def act(was):
        to = other(was)
        rc, out = patronictl(was, "switchover", "--leader", was, "--candidate", to, "--force")
        return to, f"patronictl switchover {was} -> {to}: rc {rc} {out.splitlines()[-1][:100] if out else ''}"
    ok, now = under_load(ds, label, act)
    return follows(ds, other(now), label) and ok


def t_lose(ds):
    def act(was):
        pids = patroni_pid(was)
        pm = postmaster_pid(was)
        for p in pids + ([pm] if pm else []):
            try:
                os.kill(p, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return other(was), f"killed {was}'s Patroni {pids} and postmaster {pm} (SIGKILL)"
    ok, now = under_load(ds, "lose", act, settle=30)
    return ok


def t_rejoin(ds):
    lost = [n for n in NAMES if rest(n, "/health")[0] is None]
    if not lost:
        say("rejoin: no node is down")
        return True
    name = lost[0]
    files_before = M.cache_files(NODES[name][0])
    t0 = time.time()
    start_patroni(name)
    ok = follows(ds, name, "rejoin")
    rewound = patroni_lines(name, r"(?i)rewind")
    say(f"[rejoin] {name}: Patroni's rewind lines {rewound[-4:]}; files before {files_before}; after {M.cache_files(NODES[name][0])}")
    # (whether Patroni ran pg_rewind is recorded, not judged: in synchronous mode the lost leader often has no WAL
    # the new leader lacks, and Patroni then rejoins it without a rewind. The rejoin passes if the node follows
    # with the same rows and exact answers; once.py F2 runs pg_rewind with calipers caches itself)
    record("rejoin_rewind", ok, node=name, rewound=any("pg_rewind" in l or "rewind" in l.lower() for l in rewound),
           rewind_lines=len(rewound), took_s=f"{time.time() - t0:.1f}", last_rewind_line=(rewound[-1][-150:] if rewound else ""))
    return ok


def t_failback(ds):
    return t_switchover(ds, "failback")


def t_clean(ds=None, keep_dir=True):
    for n in NAMES:
        for p in patroni_pid(n):
            try:
                os.kill(p, signal.SIGTERM)
            except ProcessLookupError:
                pass
    for n in NAMES:
        wait_for(lambda: not patroni_pid(n), 60, 0.5)
        if NODES[n][0].exists() and M.running(node(n)):
            M.stop(node(n), "fast")
    r = subprocess.run(["pgrep", "-f", f"{ETCD} --name e1"], capture_output=True, text=True)
    for p in r.stdout.split():
        try:
            os.kill(int(p), signal.SIGTERM)
        except ProcessLookupError:
            pass
    time.sleep(1)
    if not keep_dir and DIR.exists():
        subprocess.run(["rm", "-rf", "--", str(DIR)], check=True)
    elif keep_dir:
        for n in NAMES:
            if NODES[n][0].exists():
                subprocess.run(["rm", "-rf", "--", str(NODES[n][0])], check=True)


TESTS = {"setup": t_setup, "switchover": t_switchover, "lose": t_lose, "rejoin": t_rejoin, "failback": t_failback, "clean": t_clean}

if __name__ == "__main__":
    ds = Dataset(M.DS)
    names = sys.argv[1:] or list(TESTS)
    try:
        for name in [n for n in names if n != "clean"]:
            say(f"== {name}")
            TESTS[name](ds)
    finally:
        for p in M.PROCS:
            if p.is_alive():
                p.terminate()
        if "clean" in names:
            t_clean(ds)
        else:
            say("(nodes left running; `patroni.py clean` stops them)")
    print("\n".join(f"{'pass' if ok else 'FAIL'}  {t}" for t, ok in results))
    sys.exit(0 if all(ok for _, ok in results) else 1)
