"""cutfs: a FUSE file system that loses what was not synced when the power is cut.

A pass-through over a backing directory with one difference: data written to a file reaches the
backing file only when the file is synced (fsync, fdatasync, or msync with MS_SYNC, which the
kernel sends as an fsync). Until then the layer holds it in memory, in 4 KB pages, and reads see it.
A file opened with O_SYNC or O_DSYNC writes through at once.

The cut. Writing "cut" to the control file /.cutfs-ctl (as root) stops the layer:
  - each held page is written to the backing file with probability KEEP and dropped otherwise, as
    an OS may have written back any subset of its dirty pages, in any order, before the power went
    (KEEP 0 drops them all; a kept page of a file whose other pages are dropped is a torn write);
  - in STRICT mode, every create, rename, unlink, mkdir, rmdir, link and symlink that no fsync of
    its directory made durable is undone, newest first (POSIX lets a file system lose them, and
    Postgres's durable_rename and pg_calipers's sync_dir fsync the directory for that reason);
  - every later write is dropped, and the report (JSON) goes to the REPORT path.
Without STRICT, those directory changes are durable at once (closer to ext4, whose journal commit at
any fsync carries them). Truncation, chmod, chown and times are applied at once in both modes.

An unlinked or replaced file is kept as a hard link in a stash (.cutfs-stash in the backing root)
until its change is durable, so that STRICT can put it back.

Usage (as root): python -I lab/vec/cutfs.py BACKING MOUNT REPORT [KEEP] [STRICT] [SEED]
"""
import errno, json, os, random, resource, stat, sys, threading, time, uuid
from fuse import FUSE, FuseOSError, Operations, fuse_get_context

PAGE = 4096
STASH = ".cutfs-stash"
CTL = "/.cutfs-ctl"
NOT_TO_BACKING = os.O_ACCMODE | os.O_APPEND | os.O_TRUNC | os.O_CREAT | os.O_EXCL | getattr(os, "O_DIRECT", 0)
SYNC_FLAGS = os.O_SYNC | os.O_DSYNC


class Held:
    """The unsynced pages of one file (inode), its size as readers see it, and an fd that keeps the
    inode reachable after its names go."""
    __slots__ = ("pages", "size", "fd", "path")

    def __init__(self, size, fd, path):
        self.pages, self.size, self.fd, self.path = {}, size, fd, path


class CutFS(Operations):
    def __init__(self, root, report, keep, strict, seed):
        self.root = os.path.realpath(root)
        self.stash = os.path.join(self.root, STASH)
        os.makedirs(self.stash, exist_ok=True)
        self.report_path, self.keep, self.strict = report, keep, strict
        self.rng = random.Random(seed)
        self.mu = threading.RLock()  # (not self.lock: fusepy calls the method named after each FUSE operation, and lock is one)
        self.held = {}       # inode -> Held
        self.fds = {}        # fh (a backing fd of ours) -> inode
        self.sync_fh = set() # fhs opened with O_SYNC or O_DSYNC
        self.log = []        # STRICT: [dict(op, dir, ...)] in the order done, not yet durable
        self.cut = False
        self.t0 = time.time()
        self.n = dict(writes=0, write_bytes=0, fsyncs=0, fsyncdirs=0, synced_pages=0, writes_after_cut=0,
                      dir_changes=0, dir_changes_durable=0)

    # paths

    def _b(self, path):
        return os.path.join(self.root, path.lstrip("/"))

    def _parent_ino(self, path):
        return os.lstat(os.path.dirname(self._b(path).rstrip("/")) or self.root).st_ino

    def _ino(self, fh, path):
        ino = self.fds.get(fh)
        return ino if ino is not None else os.lstat(self._b(path)).st_ino

    # held pages

    def _held(self, ino, fh, path):
        h = self.held.get(ino)
        if h is None:
            h = self.held[ino] = Held(os.fstat(fh).st_size, os.dup(fh), path)
        h.path = path
        return h

    def _flush(self, ino):
        """Writes a file's held pages to the backing file (not yet fsynced there)."""
        h = self.held.pop(ino, None)
        if h is None:
            return
        for p, page in sorted(h.pages.items()):
            start = p * PAGE
            if start < h.size:
                os.pwrite(h.fd, page[:min(PAGE, h.size - start)], start)
                self.n["synced_pages"] += 1
        if os.fstat(h.fd).st_size < h.size:
            os.ftruncate(h.fd, h.size)
        os.close(h.fd)

    def _forget_if_gone(self, ino, nlink):
        """Drops the held pages of an inode that has no name and no open fd of a caller left (its
        number may be given to a new file)."""
        if nlink == 0 and ino in self.held and ino not in self.fds.values():
            os.close(self.held.pop(ino).fd)

    # the control file

    def _cut(self):
        self.cut = True
        held = kept = dropped = torn = 0
        lost = {}
        for ino, h in list(self.held.items()):
            k = d = 0
            for p, page in sorted(h.pages.items()):
                start = p * PAGE
                if start >= h.size:
                    continue
                held += 1
                if self.keep > 0 and self.rng.random() < self.keep:
                    os.pwrite(h.fd, page[:min(PAGE, h.size - start)], start)
                    k += 1
                else:
                    d += 1
            kept += k
            dropped += d
            torn += bool(k and d)
            if d:
                lost[h.path] = lost.get(h.path, 0) + d
            os.close(h.fd)
        self.held.clear()
        undone, undo_errors = [], []
        for e in reversed(self.log):
            try:
                self._undo(e)
                undone.append(f"{e['op']} {e['path']}")
            except OSError as x:
                undo_errors.append(f"{e['op']} {e['path']}: {x}")
        self.log.clear()
        os.sync()
        rep = dict(keep=self.keep, strict=self.strict, seconds=round(time.time() - self.t0, 1), held_pages=held,
                   kept_pages=kept, dropped_pages=dropped, torn_files=torn, files_losing_pages=len(lost),
                   lost_pages_by_file=dict(sorted(lost.items(), key=lambda kv: -kv[1])[:40]),
                   undone=len(undone), undone_ops=undone[:60], undo_errors=undo_errors, **self.n)
        with open(self.report_path, "w") as f:
            json.dump(rep, f, indent=1)

    def _undo(self, e):
        op, b = e["op"], self._b(e["path"])
        if op in ("create", "link", "symlink"):
            os.unlink(b)
        elif op == "mkdir":
            os.rmdir(b)
        elif op == "rmdir":
            os.mkdir(b, e["mode"])
            os.chown(b, e["uid"], e["gid"])
        elif op == "unlink":
            os.link(e["stash"], b)
            os.unlink(e["stash"])
        elif op == "rename":
            os.rename(self._b(e["new"]), b)
            if e.get("stash"):
                os.link(e["stash"], self._b(e["new"]))
                os.unlink(e["stash"])

    def _live(self):
        if self.cut:  # the power is off: nothing changes any more
            raise FuseOSError(errno.EIO)

    def _note(self, op, path, dir_path=None, **kw):
        if self.strict:
            self.log.append(dict(op=op, path=path, dir=self._parent_ino(dir_path or path), **kw))
        self.n["dir_changes"] += 1

    def _stash(self, b):
        s = os.path.join(self.stash, uuid.uuid4().hex)
        os.link(b, s)
        return s

    # metadata

    def getattr(self, path, fh=None):
        if path == CTL:
            now = time.time()
            return dict(st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_size=0, st_uid=0, st_gid=0,
                        st_atime=now, st_mtime=now, st_ctime=now)
        with self.mu:
            st = os.lstat(self._b(path))
            d = {k: getattr(st, k) for k in ("st_atime", "st_ctime", "st_gid", "st_mode", "st_mtime", "st_nlink",
                                              "st_size", "st_uid", "st_blocks")}
            h = self.held.get(st.st_ino) if stat.S_ISREG(st.st_mode) else None
            if h is not None:
                d["st_size"] = h.size
                d["st_blocks"] = max(st.st_blocks, (h.size + 511) // 512)
            return d

    def readdir(self, path, fh):
        names = os.listdir(self._b(path))
        if path == "/":
            names = [n for n in names if n != STASH] + [CTL[1:]]
        return [".", ".."] + names

    def readlink(self, path):
        return os.readlink(self._b(path))

    def statfs(self, path):
        sv = os.statvfs(self._b(path))
        return {k: getattr(sv, k) for k in ("f_bavail", "f_bfree", "f_blocks", "f_bsize", "f_favail", "f_ffree",
                                             "f_files", "f_flag", "f_frsize", "f_namemax")}

    def chmod(self, path, mode):
        os.chmod(self._b(path), mode)

    def chown(self, path, uid, gid):
        os.lchown(self._b(path), uid, gid)

    def utimens(self, path, times=None):
        os.utime(self._b(path), times, follow_symlinks=False)

    def mkdir(self, path, mode):
        with self.mu:
            self._live()
            b = self._b(path)
            os.mkdir(b, mode)
            uid, gid, _ = fuse_get_context()
            os.chown(b, uid, gid)
            self._note("mkdir", path)

    def rmdir(self, path):
        with self.mu:
            self._live()
            b = self._b(path)
            st = os.lstat(b)
            os.rmdir(b)
            self._note("rmdir", path, mode=stat.S_IMODE(st.st_mode), uid=st.st_uid, gid=st.st_gid)

    def unlink(self, path):
        with self.mu:
            self._live()
            b = self._b(path)
            st = os.lstat(b)
            s = self._stash(b) if self.strict and not stat.S_ISDIR(st.st_mode) else None
            os.unlink(b)
            self._note("unlink", path, stash=s)
            if s is None:
                self._forget_if_gone(st.st_ino, st.st_nlink - 1)

    def rename(self, old, new):
        with self.mu:
            self._live()
            bn = self._b(new)
            try:
                st = os.lstat(bn)
            except FileNotFoundError:
                st = None
            s = self._stash(bn) if self.strict and st is not None and not stat.S_ISDIR(st.st_mode) else None
            os.rename(self._b(old), bn)
            self._note("rename", old, dir_path=new, new=new, stash=s)
            if st is not None and s is None and not stat.S_ISDIR(st.st_mode):
                self._forget_if_gone(st.st_ino, st.st_nlink - 1)

    def link(self, target, source):
        with self.mu:
            self._live()
            os.link(self._b(source), self._b(target))
            self._note("link", target)

    def symlink(self, target, source):
        with self.mu:
            self._live()
            b = self._b(target)
            os.symlink(source, b)
            uid, gid, _ = fuse_get_context()
            os.lchown(b, uid, gid)
            self._note("symlink", target)

    def truncate(self, path, length, fh=None):
        if path == CTL:
            return 0
        with self.mu:
            if self.cut:
                raise FuseOSError(errno.EIO)
            b = self._b(path)
            ino = os.lstat(b).st_ino
            os.truncate(b, length)
            h = self.held.get(ino)
            if h is not None:
                last = (length + PAGE - 1) // PAGE
                for p in [p for p in h.pages if p >= last]:
                    del h.pages[p]
                if length % PAGE and (length // PAGE) in h.pages:
                    h.pages[length // PAGE][length % PAGE:] = bytes(PAGE - length % PAGE)
                h.size = length

    # files

    def _open_backing(self, b, flags, mode=0o600):
        return os.open(b, (flags & ~NOT_TO_BACKING) | os.O_RDWR, mode)

    def open(self, path, flags):
        if path == CTL:
            return 0
        with self.mu:
            fd = self._open_backing(self._b(path), flags)
            self.fds[fd] = os.fstat(fd).st_ino
            if flags & SYNC_FLAGS:
                self.sync_fh.add(fd)
            if flags & os.O_TRUNC:
                self.truncate(path, 0)
            return fd

    def create(self, path, mode, fi=None):
        with self.mu:
            if self.cut:
                raise FuseOSError(errno.EIO)
            b = self._b(path)
            existed = os.path.lexists(b)
            fd = os.open(b, os.O_RDWR | os.O_CREAT, mode)
            uid, gid, _ = fuse_get_context()
            os.fchown(fd, uid, gid)
            ino = os.fstat(fd).st_ino
            if not existed and ino in self.held:  # a reused inode number: what was held is no one's
                os.close(self.held.pop(ino).fd)
            self.fds[fd] = ino
            if not existed:
                self._note("create", path)
            return fd

    def read(self, path, size, off, fh):
        if path == CTL:
            return b""
        with self.mu:
            h = self.held.get(self.fds.get(fh))
            if h is None:
                return os.pread(fh, size, off)
            if off >= h.size:
                return b""
            size = min(size, h.size - off)
            buf = bytearray(os.pread(fh, size, off))
            if len(buf) < size:
                buf.extend(bytes(size - len(buf)))
            for p in range(off // PAGE, (off + size - 1) // PAGE + 1):
                page = h.pages.get(p)
                if page is not None:
                    a, z = max(off, p * PAGE), min(off + size, (p + 1) * PAGE)
                    buf[a - off:z - off] = page[a - p * PAGE:z - p * PAGE]
            return bytes(buf)

    def write(self, path, data, off, fh):
        if path == CTL:
            if data.strip() == b"cut":
                with self.mu:
                    if not self.cut:
                        self._cut()
            return len(data)
        with self.mu:
            if self.cut:
                self.n["writes_after_cut"] += 1
                return len(data)
            self.n["writes"] += 1
            self.n["write_bytes"] += len(data)
            ino = self.fds[fh]
            h = self._held(ino, fh, path)
            end = off + len(data)
            for p in range(off // PAGE, (end - 1) // PAGE + 1):
                page = h.pages.get(p)
                if page is None:
                    page = bytearray(PAGE)
                    base = os.pread(fh, PAGE, p * PAGE) if p * PAGE < h.size else b""
                    page[:len(base)] = base
                    if p * PAGE + len(base) > h.size:  # bytes past what readers see are not the file's
                        page[max(0, h.size - p * PAGE):] = bytes(PAGE - max(0, h.size - p * PAGE))
                    h.pages[p] = page
                a, z = max(off, p * PAGE), min(end, (p + 1) * PAGE)
                page[a - p * PAGE:z - p * PAGE] = data[a - off:z - off]
            h.size = max(h.size, end)
            if fh in self.sync_fh:
                self._flush(ino)
                os.fsync(fh)
            return len(data)

    def fsync(self, path, datasync, fh):
        if path == CTL:
            return 0
        with self.mu:
            if self.cut:
                raise FuseOSError(errno.EIO)
            self.n["fsyncs"] += 1
            self._flush(self._ino(fh, path))
            (os.fdatasync if datasync else os.fsync)(fh)
            return 0

    def fsyncdir(self, path, datasync, fh):
        with self.mu:
            if self.cut:
                raise FuseOSError(errno.EIO)
            self.n["fsyncdirs"] += 1
            b = self._b(path)
            ino = os.lstat(b).st_ino
            keep = []
            for e in self.log:
                if e["dir"] == ino:
                    self.n["dir_changes_durable"] += 1
                    if e.get("stash"):
                        nlink = os.lstat(e["stash"]).st_nlink
                        st_ino = os.lstat(e["stash"]).st_ino
                        os.unlink(e["stash"])
                        self._forget_if_gone(st_ino, nlink - 1)
                else:
                    keep.append(e)
            self.log = keep
            fd = os.open(b, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            return 0

    def flush(self, path, fh):
        return 0

    def release(self, path, fh):
        if path == CTL:
            return 0
        with self.mu:
            ino = self.fds.pop(fh, None)
            self.sync_fh.discard(fh)
            nlink = os.fstat(fh).st_nlink
            os.close(fh)
            if ino is not None:
                self._forget_if_gone(ino, nlink)
            return 0


def main():
    back, mount, report = sys.argv[1:4]
    keep = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
    strict = len(sys.argv) > 5 and sys.argv[5] in ("1", "strict", "true")
    seed = int(sys.argv[6]) if len(sys.argv) > 6 else 0
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))  # an fd for each file with held pages
    FUSE(CutFS(back, report, keep, strict, seed), mount, foreground=True, nothreads=True, allow_other=True,
         default_permissions=True, fsname="cutfs", attr_timeout=0, entry_timeout=0, big_writes=True,
         max_write=131072)


if __name__ == "__main__":
    main()
