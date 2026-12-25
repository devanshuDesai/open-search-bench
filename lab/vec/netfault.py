"""Network faults that multinode.py's proxy cannot make, and its failover over slower links.

multinode.py's proxy adds a delay, caps bandwidth, and cuts a link by closing its connections, so that each end gets a
reset at once. Real networks also lose packets, and a partition often drops every packet without a reset, so that each
end waits for its own timeouts. This script runs multinode.py's tests, and one of its own, inside lab/vec/loonly.sh (a
network namespace of its own with only loopback; Postgres still listens on 127.0.0.1), where nft rules drop packets on
the proxies' ports:

  lossy      1% of the packets in each direction dropped on every proxied link (clients, replication, pg_basebackup,
             pg_rewind). Then multinode's sync test (a synchronous standby read after each commit, 2 ms and 20 ms one
             way), its failover test (two failovers under writes, the old primary rewound with pg_rewind) and its
             partition test (a standby cut while the primary folds and runs REINDEX CONCURRENTLY), the last two with
             every link at 20 ms one way. Rows: `multinode` with test=lossy_<multinode's test name>.
  blackhole  A primary P and its asynchronous standby S (2 ms links, no loss). S's replication link drops every packet
             in both directions (no reset: S's WAL receiver waits for wal_receiver_timeout, and its reconnects time
             out) while a writer on P folds about 3 times a second, until P has folded at least 150 times. pg_calipers's
             metapage keeps the last 128 folds' history, and a cache older than that cannot be folded forward. A
             checker runs multinode's exactness check on S throughout. After the link heals, S must catch up, hold P's
             rows, and answer exactly; P must hold every acknowledged write. Rows: `multinode` with test=blackhole_*.
  clean      stop and remove the clusters.

Usage (root): sh lab/vec/loonly.sh .venv/bin/python -I lab/vec/netfault.py [test ...]   (default: lossy blackhole clean)
Run it as CPU work (/root/vecbench/work.sh). It refuses to run outside a network namespace of its own, so that its
nft rules can never touch the machine's network.
"""
import os, re, signal, subprocess, sys, time

import numpy as np

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from common import Dataset
import multinode as mn
import ops

PORTS = sorted({p for p, _ in mn.LINKS.values()})
PREFIX, EXTRA = [""], [{}]
_record = mn.record


def record(test, ok, **fields):
    _record(PREFIX[0] + test, ok, **EXTRA[0], **fields)


mn.record = record  # (multinode's tests look the name up at each call)


def private_netns():
    """A namespace whose only network device is loopback (what loonly.sh makes): no rule here can reach a real one."""
    import socket
    return [n for _, n in socket.if_nameindex()] == ["lo"]


def rules(loss_permille=0, black=()):
    """The namespace's only nft table: every packet to or from a proxy port counted, then `black` ports' packets all
    dropped, then the others' each dropped with probability loss_permille / 1000 (at the input hook: the sender's
    stack never hears of it, as with a loss on the wire)."""
    ports = ", ".join(map(str, PORTS))
    body = [f"  tcp dport {{ {ports} }} counter", f"  tcp sport {{ {ports} }} counter"]
    if black:
        b = ", ".join(map(str, black))
        body += [f"  tcp dport {{ {b} }} counter drop", f"  tcp sport {{ {b} }} counter drop"]
    if loss_permille:
        body += [f"  tcp dport {{ {ports} }} numgen random mod 1000 < {loss_permille} counter drop",
                 f"  tcp sport {{ {ports} }} numgen random mod 1000 < {loss_permille} counter drop"]
    script = ("table inet netfault\ndelete table inet netfault\ntable inet netfault {\n"
              " chain input {\n  type filter hook input priority 0; policy accept;\n" + "\n".join(body) + "\n }\n}\n")
    subprocess.run(["nft", "-f", "-"], input=script, text=True, check=True)


def counts():
    """(packets seen on proxy ports, packets dropped) since the rules were last set."""
    out = subprocess.run(["nft", "list", "table", "inet", "netfault"], capture_output=True, text=True).stdout
    n = [int(x) for x in re.findall(r"packets (\d+)", out)]
    return sum(n[:2]), sum(n[2:])


class FaultNet(mn.Net):
    """multinode's proxies, with a floor under every delay."""
    floor_ms = 0

    def add(self, name, delay_ms=0, bw=None, target=None):
        return super().add(name, max(delay_ms, self.floor_ms), bw, target)

    def delay(self, names, ms):
        super().delay(names, max(ms, self.floor_ms))


ALL = ["a_cli", "b_cli", "c_cli", "to_a", "to_b", "c_up"]


def t_lossy(ds):
    PREFIX[0] = "lossy_"
    rules(loss_permille=10)
    EXTRA[0] = dict(net_loss="1%/direction", net_floor_ms=0)
    try:
        mn.NET.floor_ms = 0
        mn.t_sync(ds)  # (its own 2 ms and 20 ms)
        seen, dropped = counts()
        mn.say(f"lossy: after sync, {dropped} of {seen} packets dropped")
        mn.NET.floor_ms = 20
        EXTRA[0]["net_floor_ms"] = 20
        mn.NET.delay(ALL, 20)
        mn.say(f"lossy: rtt to A {mn.rtt_ms(mn.link_ci('a_cli')):.1f} ms")
        mn.t_failover(ds)
        mn.t_partition(ds)
        seen, dropped = counts()
        mn.say(f"lossy: in all, {dropped} of {seen} packets dropped ({100 * dropped / max(seen, 1):.2f}%)")
        _record("lossy_packets", seen > 0 and dropped > 0, packets_seen=seen, packets_dropped=dropped)
    finally:
        rules()
        mn.NET.floor_ms = 0
        PREFIX[0], EXTRA[0] = "", {}


EXPECTED_NET = re.compile(r"terminating walreceiver due to timeout|could not receive data from WAL stream|could not connect to the primary"
                          r"|could not send data to WAL stream|connection to server .* failed|server closed the connection|timeout expired")


def t_blackhole(ds, min_folds=150, min_s=75, max_s=400):
    A, B, C = mn.A, mn.B, mn.C
    PREFIX[0], EXTRA[0] = "", {}
    rules()
    for n in (C, B, A):
        mn.drop(n)
    for name in ALL:
        try:
            mn.NET.add(name, delay_ms=2)
        except RuntimeError:
            mn.NET.delay([name], 2)
    mn.init(A)
    build = mn.load(A, ds)
    mn.basebackup("to_a", B, "nodeb")  # (asynchronous: synchronous_standby_names stays empty)
    P, S, p_cli, s_cli, s_up = A, B, "a_cli", "b_cli", "to_a"
    mn.wait_replay(mn.link_ci(s_cli), mn.current_lsn(mn.ci(P[1])))
    ex0 = mn.exact_on(mn.link_ci(s_cli), ds.queries[:20])  # (S makes its cache before the cut)
    with mn.connect(mn.ci(S[1])) as c:
        timeouts = {k: c.execute(f"SHOW {k}").fetchone()[0] for k in ("wal_receiver_timeout", "wal_retrieve_retry_interval")}
    mn.say(f"blackhole: A built in {build:.1f} s; B streams through {s_up}; B exact before {ex0[:2]}; B {timeouts}")
    with mn.connect(mn.ci(P[1])) as c:
        m0 = ops.info(c)
    pos_s = mn.log_pos(S)
    cur = mn.SPAWN.Value("i", 0)
    initial = mn.snapshot_log(mn.link_ci(p_cli))
    ps, paths, stop_evt = mn.run_writers([mn.link_ci(p_cli)], cur, 1, 40, max_s + 200, "black", sync="local", maint=(0.3, 1e9), phase=7)
    q, cstop = mn.SPAWN.Queue(), mn.SPAWN.Event()
    chk = mn.SPAWN.Process(target=mn.checker, args=(mn.link_ci(s_cli), max_s + 300, 700, q, cstop))
    chk.start()
    mn.PROCS.append(chk)
    time.sleep(15)
    port = mn.LINKS[s_up][0]
    rules(black=[port])
    t_cut = time.time()
    with mn.connect(mn.ci(P[1])) as c:
        f_cut = ops.info(c)["fold"]
    with mn.connect(mn.link_ci(s_cli)) as c:
        f_s_cut = ops.info(c)["fold"]
    mn.say(f"blackhole on port {port} (S's upstream) at P fold {f_cut}, S fold {f_s_cut}")
    while True:
        time.sleep(5)
        with mn.connect(mn.ci(P[1])) as c:
            f_now = ops.info(c)["fold"]
        el = time.time() - t_cut
        if (el >= min_s and f_now - f_cut >= min_folds) or el >= max_s:
            break
    with mn.connect(mn.link_ci(s_cli)) as c:
        m_s = ops.info(c)
        recv = c.execute("SELECT status, last_msg_receipt_time FROM pg_stat_wal_receiver").fetchall()
    seen, dropped = counts()
    rules()
    t_heal = time.time()
    mn.say(f"healed after {t_heal - t_cut:.0f} s: P fold {f_now} ({f_now - f_cut} folds in the cut), S still at fold {m_s['fold']}; "
           f"S's WAL receiver then {recv}; {dropped} of {seen} packets dropped")
    s_catch = mn.wait_replay(mn.link_ci(s_cli), mn.current_lsn(mn.ci(P[1])))
    time.sleep(20)
    stop_evt.set()
    for p in ps:
        p.join()
    cstop.set()
    rst = q.get(timeout=600)
    chk.join()
    lsn = mn.current_lsn(mn.ci(P[1]))
    s_final = mn.wait_replay(mn.link_ci(s_cli), lsn)
    logs = [mn.load_log(p) for p in paths]
    st = mn.xact_status(mn.ci(P[1]), sorted({int(x) for L in logs for x in L["xids"]}))
    coms = [np.array([st.get(int(x)) == "committed" for x in L["xids"]], dtype=bool) for L in logs]
    acked_lost = sum(int((L["acked"] & ~cm & (L["hits"] > 0)).sum()) for L, cm in zip(logs, coms))
    rc = mn.rows_check(ds, mn.link_ci(p_cli), logs, coms, initial)
    del initial
    t_ex = time.time()
    ex = mn.exact_on(mn.link_ci(s_cli), ds.queries[:100])
    ex_s = time.time() - t_ex
    same, n_p, n_s = mn.same_rows(mn.ci(P[1]), mn.link_ci(s_cli))
    with mn.connect(mn.link_ci(s_cli)) as c:
        m_s_end = ops.info(c)
    with mn.connect(mn.ci(P[1])) as c:
        m_end = ops.info(c)
    lines = mn.node_log(S, pos_s)
    net = [l for l in lines if EXPECTED_NET.search(l)]
    issues = [l for l in mn.interesting(lines) if not EXPECTED_NET.search(l)]
    fwd = [l for l in lines if "folded the cache" in l]
    remade = [l for l in lines if "made the cache" in l and "from the table" in l]
    mn.say(f"blackhole: writer {sum(len(L['xids']) for L in logs)} transactions, errors {[e for L in logs for e in L['errors']][:5]}; P rows {rc}\n"
           f"    checker on S: {rst}\n    S after: exact {ex[:3] if ex else None} in {ex_s:.1f} s; same rows {same} ({n_p}/{n_s}); S fold {m_s_end['fold']}, P fold {m_end['fold']}\n"
           f"    S log ({len(lines)} lines; network {len(net)}; folded forward {len(fwd)}; made from the table {len(remade)}):\n      "
           + "\n      ".join(lines[-20:]))
    record("blackhole_standby", ex is not None and ex[1] == 0 and same and not issues and rst["bad"] == 0 and rst["checked"] > 0,
           cut_s=f"{t_heal - t_cut:.0f}", folds_during_cut=f"{f_cut}->{f_now}", folds_behind=f_now - m_s["fold"], standby_fold_at_heal=m_s["fold"],
           packets_dropped=dropped, catch_up_s=f"{s_catch or -1:.1f}", exact_checked=ex[0] if ex else "no index",
           exact_mismatched=ex[1] if ex else "no index", first_exact_s=f"{ex_s:.1f}", same_rows=same, rows=n_s,
           during_checked=rst["checked"], during_mismatched=rst["bad"], during_noindex=rst["noindex"], during_errors=rst["errors"],
           folded_forward=len(fwd), made_from_table=len(remade), network_log_lines=len(net), log_issues=len(issues),
           wal_receiver_timeout=timeouts["wal_receiver_timeout"])
    record("blackhole_primary", acked_lost == 0 and not (rc["missing"] or rc["extra"] or rc["changed_vectors"] or rc["model_mismatch"]),
           transactions=sum(len(L["xids"]) for L in logs), acked_lost=acked_lost, **rc, fold_start=m0["fold"], fold_end=m_end["fold"])
    if issues:
        mn.say("issues:\n      " + "\n      ".join(issues[:20]))


TESTS = {"lossy": t_lossy, "blackhole": t_blackhole, "clean": mn.t_clean}


def main():
    if os.geteuid() != 0 or not private_netns():
        sys.exit("run as root inside lab/vec/loonly.sh (a network namespace of its own)")
    names = sys.argv[1:] or ["lossy", "blackhole", "clean"]
    unknown = [n for n in names if n not in TESTS]
    if unknown:
        sys.exit(f"unknown tests {unknown}; tests: {' '.join(TESTS)}")
    ds = Dataset(mn.DS)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    mn.NET = FaultNet()
    try:
        for n in names:
            mn.say(f"== {n}")
            TESTS[n](ds)
    finally:
        try:
            rules()
        except Exception:
            pass
        for p in mn.PROCS:
            if p.is_alive():
                p.terminate()
                p.join(5)
        for node in mn.NODES:
            if node[0].exists() and mn.running(node):
                mn.stop(node, "immediate")
        mn.NET.close()
        if "clean" in names:
            import shutil
            shutil.rmtree(mn.DIR, ignore_errors=True)
    print("\n".join(f"{'pass' if ok else 'FAIL'}  {t}" for t, ok in mn.results))
    return 0 if all(ok for _, ok in mn.results) else 1


if __name__ == "__main__":
    sys.exit(main())
