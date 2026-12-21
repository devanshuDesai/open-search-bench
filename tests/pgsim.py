"""A stateful stand-in for a bitbm25 server, enough for the per-task release check's cases
(bench.releasepaths): a pending list in pages, flushes into segments, VACUUM, DELETE, the public
JSON and pg_relation_size. Not Postgres: it keeps the numbers the cases read consistent."""

import contextlib
import os
import re
import threading
import time
import types

PAGE = 8000  # usable bytes a pending page holds
BLOCK = 8192


class Sim:
    def __init__(self, binary="t9", data_dir="/nonexistent", ratio=0.4, capacity=8100, merge_at=4, delay=0.0, cold_builds=False, merge_every=2,
                 cancel_flushes=0, other_owner_at_cancel=False):
        self.merge_at, self.delay = merge_at, delay  # delay: seconds a VACUUM or a query takes
        self.merge_every = merge_every  # merge_on_insert: every merge_every-th flush merges two segments
        # the next cancel_flushes flushing single-row INSERTs while a claim monitor's session is open are cancelled after their claim,
        # when its pg_cancel_backend comes;
        # with other_owner_at_cancel the first also leaves an owner record that isn't a dead writer's (the pending list's, made by its
        # append: alloc.rs hold_for_pending), which the next flush's swap frees
        self.cancel_flushes, self.other_owner_at_cancel, self.other_owner = cancel_flushes, other_owner_at_cancel, 0
        self.cancel_asked, self.monitors = threading.Event(), 0
        self.cold_builds = cold_builds  # a VACUUM or a query builds one cache file to a temporary name of its own while it runs (cache.rs)
        self.binary, self.data_dir, self.ratio, self.capacity = binary, data_dir, ratio, capacity
        self.threshold, self.blocks, self.free, self.retired = 64 << 20, 2, 0, 0
        self.generation, self.segments, self.seg_bytes, self.excluded, self.seg_rows = 0, 0, 0, 0, 0
        self.pending_rows, self.pending_bytes, self.pending_pages, self.last_fill = 0, 0, 0, PAGE
        self.flushes, self.deleted, self.claims, self.rows, self.live = 0, 0, 0, set(), set()
        self.sizes, self.cache_files, self.events = [], 0, []
        self.reloptions = {}
        self.tables = {}
        self.shared_buffers = "1GB"
        self.lock = threading.RLock()

    # the pending list and its flush
    def add_row(self, n: int):
        rec = n + 30
        if self.pending_pages == 0 or self.last_fill + rec > PAGE:
            if self.free:
                self.free -= 1
            else:
                self.blocks += 1
            self.pending_pages += 1
            self.last_fill = 0
        self.last_fill += rec
        self.pending_rows += 1
        self.pending_bytes += rec

    def flush(self):
        if not self.pending_rows:
            return
        self.segments += 1
        nbytes = int(self.pending_bytes * self.ratio) + 100
        pages = nbytes // self.capacity + 1
        self.seg_bytes += nbytes
        self.seg_rows += self.pending_rows
        took = min(self.free, pages)
        self.free -= took
        self.blocks += pages - took  # the claim extends the file for what no free page covers
        self.retired += self.pending_pages  # a VACUUM past the horizon makes them free
        self.generation += 1
        self.flushes += 1
        self.other_owner = 0
        self.pending_rows = self.pending_bytes = self.pending_pages = 0
        self.last_fill = PAGE
        self.cache_files = min(self.segments, 64)

    def insert(self, texts):
        """The outcomes of the flushes the rows caused: "no_run" or "merges" (merge_on_insert: every merge_every-th flush merges two segments)."""
        out = []
        with self.lock:
            for t in texts:
                self.add_row(len(t))
                if self.pending_bytes >= self.threshold or self.pending_rows >= 16_384:
                    self.flush()
                    if self.reloptions.get("merge_on_insert") == "true":
                        if self.flushes % self.merge_every == 0:
                            self.segments -= 1
                            self.generation += 1
                            out.append("merges")
                        else:
                            out.append("no_run")
                    else:
                        out.append("")
        return out

    def info(self):
        return {"generation": self.generation, "segments": {"count": self.segments, "rows": self.seg_rows, "excluded": self.excluded, "bytes": self.seg_bytes},
                "pending": {"rows": self.pending_rows, "bytes": self.pending_bytes, "max_mutable_segment_size": self.threshold},
                "metapage": {"claims": self.claims + self.other_owner + (1 if self.pending_pages else 0), "bytes": 100, "capacity": self.capacity,
                             **({"free_runs": self.free, "claims_by_owner": {"pending": self.other_owner + (1 if self.pending_pages else 0), "released": 0, "live": 0,
                                                                              "ended": self.claims}} if self.binary.startswith("head") else {})},  # fixes 1 and 4, head only
                "cache": {"files": self.cache_files, "bytes": self.cache_files * 4096}}

    def flushes_with(self, n: int) -> bool:
        return self.pending_bytes + n + 30 >= self.threshold or self.pending_rows + 1 >= 16_384

    def vacuum(self):
        if self.pending_rows:
            self.flush()
        if self.segments >= self.merge_at and "max_merged_segment_size" not in self.reloptions:
            self.free += self.segments * 6
            self.segments, self.generation = 1, self.generation + 2
        self.free += self.retired
        self.retired = 0
        if self.deleted:
            self.excluded += self.deleted
            self.generation += 1
            self.deleted = 0


class SimConn:
    def __init__(self, sim: Sim, name: str):
        self.s, self.name, self.row, self.rowcount, self.flushes = sim, name, (0,), 0, 0  # backend_flushes is per backend
        self.merges = {}
        self.waits = {"structure_waits": 0, "publish_wait_ms": 0.0, "publication_waits": 0}  # a merge waits once for the structure lock to publish
        self.description = [types.SimpleNamespace(name="x")]

    def __enter__(self):
        self.s.monitors += self.name == "rp-claim-monitor"
        return self

    def __exit__(self, *exc):
        self.s.monitors -= self.name == "rp-claim-monitor"
        return False

    def close(self):
        pass

    @contextlib.contextmanager
    def transaction(self):
        yield

    def cursor(self):
        return self

    @contextlib.contextmanager
    def copy(self, sql):
        s = self.s

        class Cp:
            def write_row(self, row):
                s.rows.add(row[0])

        yield Cp()

    def _count(self, outcomes):
        self.flushes += len(outcomes)
        for o in outcomes:
            if o:
                self.merges[o] = self.merges.get(o, 0) + 1
            if o == "merges":
                self.waits["structure_waits"] += 1
                self.waits["publication_waits"] += 1
                self.waits["publish_wait_ms"] += 0.5

    def _cancelled(self, n: int):
        """A flush cancelled after its claim: its row stays in the pending list (the heap row aborts), its claim in the metapage (the
        dead writer's), and what the claim extended in the file. It raises the cancel once the monitor asks for it."""
        import psycopg

        s = self.s
        with s.lock:
            s.add_row(n)
            s.claims += 1
            s.blocks += 6
            if s.other_owner_at_cancel:
                s.other_owner, s.other_owner_at_cancel = 1, False
        if not s.cancel_asked.wait(10):
            raise AssertionError("no monitor asked to cancel the flush")
        s.cancel_asked.clear()
        s.cancel_flushes -= 1
        raise psycopg.errors.QueryCanceled("canceling statement due to user request")

    def fetchone(self):
        return self.row

    def pid(self) -> int:
        return abs(hash(self.name)) % 100_000

    @contextlib.contextmanager
    def _building(self):
        """With cold_builds, this backend's temporary file of the index's first cache file while the statement runs."""
        if not self.s.cold_builds:
            yield
            return
        tmp = os.path.join(self.s.data_dir, "bitbm25_cache", "x", f"16384.1.tmp.{self.pid()}.1.0000abcd")
        open(tmp, "w").close()
        try:
            yield
        finally:
            os.remove(tmp)

    def fetchall(self):
        return getattr(self, "all", [self.row])

    def execute(self, sql, params=None, prepare=None):
        s = self.s
        self.row, self.rowcount, self.all = (0,), 0, [(0,)]
        words = sql.split()
        s.events.append((self.name, words[0] if words else "", sql[:60]))
        if sql.startswith("CREATE INDEX"):
            if " WITH (" in sql:
                body = sql[sql.index(" WITH (") + 7:-1]
                s.reloptions = {k.strip(): v.strip().strip("'") for k, _, v in (o.partition("=") for o in re.split(r",\s*", body))}
                if "max_mutable_segment_size" in s.reloptions:
                    s.threshold = int(s.reloptions["max_mutable_segment_size"])
            # an index built over rows: one segment
            if s.rows:
                s.segments, s.seg_rows, s.seg_bytes, s.generation = 1, len(s.rows), 10_000, 1
                s.cache_files = 1
        elif sql.startswith(("DROP TABLE", "CREATE TABLE")):
            if sql.startswith("DROP"):
                t = Sim(s.binary, s.data_dir, s.ratio, s.capacity, s.merge_at, s.delay, s.cold_builds, s.merge_every)
                t.lock, t.shared_buffers, t.events = s.lock, s.shared_buffers, s.events  # a server's statement log outlives its tables
                t.cancel_flushes, t.other_owner_at_cancel, t.cancel_asked, t.monitors = s.cancel_flushes, s.other_owner_at_cancel, s.cancel_asked, s.monitors
                s.__dict__.update(t.__dict__)
        elif sql.startswith("INSERT INTO") and "unnest" in sql:
            self._count(s.insert(params[1]))
            s.rows.update(params[0])
            self.rowcount = len(params[0])
        elif sql.startswith("INSERT INTO"):
            if s.cancel_flushes and s.monitors and s.flushes_with(len(params[1])):
                self._cancelled(len(params[1]))
            self._count(s.insert([params[1]]))
            self.rowcount = 1
        elif sql.startswith("ALTER INDEX"):
            m = re.search(r"max_mutable_segment_size = (\d+)", sql)
            s.threshold = int(m.group(1))
        elif sql.startswith("SET statement_timeout"):
            pass
        elif "pg_cancel_backend" in sql:
            s.cancel_asked.set()
            self.row = (True,)
        elif sql.startswith("DELETE FROM"):
            lo, hi = params
            n = len([i for i in s.rows if lo <= i < hi])
            s.rows = {i for i in s.rows if not lo <= i < hi}
            s.deleted += n
            self.rowcount = n
        elif sql.startswith("VACUUM") and "ANALYZE" not in sql:
            with self._building():
                time.sleep(s.delay)
            s.vacuum()
        elif "bitbm25.backend_flushes(), pg_relation_size" in sql:
            self.row = (self.flushes, s.blocks * BLOCK)
        elif "backend_flushes" in sql:
            self.row = (self.flushes,)
        elif "backend_merges" in sql:
            from bench import writes

            vals = {c: self.merges.get(c, 0) for c in writes.MERGE_COLUMNS}
            vals["attempts"] = sum(self.merges.values())
            vals["structure_waits"], vals["publish_wait_ms"] = self.waits["structure_waits"], self.waits["publish_wait_ms"]
            if "publication_waits" in vals:  # Task 10 fix 4's column (a build before it has none: the test drops it from MERGE_COLUMNS)
                vals["publication_waits"] = self.waits["publication_waits"]
            self.description = [types.SimpleNamespace(name=c) for c in vals]
            self.row = tuple(vals.values())
        elif "measure_waits" in sql:
            vals = {"waits": self.waits["structure_waits"], "wait_us": int(self.waits["publish_wait_ms"] * 1000), "publication_waits": self.waits["publication_waits"]}
            self.description = [types.SimpleNamespace(name=c) for c in vals]
            self.row = tuple(vals.values())
        elif "pg_relation_size" in sql:
            self.row = (s.blocks * BLOCK,)
        elif "index_info" in sql and "->>'claims'" in sql:
            self.row = (s.info()["metapage"]["claims"],)
        elif "index_info" in sql:
            self.row = (s.info(),)
        elif "measure_manifest_state" in sql and "free_runs" in sql:
            self.row = (s.free,)  # one page a run: the sim's free pages are never adjacent
        elif "pg_settings WHERE name LIKE" in sql:
            self.all = [("bitbm25.enable_pending_reuse", "on")]
        elif "reloptions" in sql and "pg_class" in sql:
            self.row = ([f"{k}={v}" for k, v in s.reloptions.items()],)
        elif "SHOW shared_buffers" in sql:
            self.row = (s.shared_buffers,)
        elif "SHOW fsync" in sql:
            self.row = ("off",)
        elif "SHOW data_directory" in sql:
            self.row = (s.data_dir,)
        elif sql.startswith("SELECT id FROM"):
            with self._building():
                time.sleep(s.delay)
            self.all = []
        elif "pg_backend_pid" in sql:
            self.row = (self.pid(),)
        return self
