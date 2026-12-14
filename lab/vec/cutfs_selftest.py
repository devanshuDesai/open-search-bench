"""Self-test of cutfs: what survives a cut, in lenient and strict mode. Run as root: python -I lab/vec/cutfs_selftest.py EMPTY_DIR"""
import json, mmap, os, subprocess, sys, time
REPO = str(__import__("pathlib").Path(__file__).resolve().parents[2])
T = sys.argv[1]
PY = REPO + "/.venv/bin/python"

def run(keep, strict):
    back, mnt, rep = f"{T}/back", f"{T}/mnt", f"{T}/rep.json"
    subprocess.run(["rm", "-rf", back, rep]); os.makedirs(back); os.makedirs(mnt, exist_ok=True)
    os.makedirs(back + "/d")  # made before the mount: durable
    p = subprocess.Popen([PY, "-I", REPO + "/lab/vec/cutfs.py", back, mnt, rep, str(keep), "1" if strict else "0", "7"],
                         stdout=open(f"{T}/fs.log", "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    for _ in range(50):
        if os.path.ismount(mnt): break
        time.sleep(0.1)
    m = mnt + "/d"
    def wr(name, data, sync=False):
        fd = os.open(f"{m}/{name}", os.O_RDWR | os.O_CREAT, 0o600); os.write(fd, data)
        if sync: os.fsync(fd)
        os.close(fd)
    def syncdir():
        fd = os.open(m, os.O_RDONLY); os.fsync(fd); os.close(fd)
    wr("b_sync_dirsync", b"B" * 5000, sync=True)
    wr("tmp", b"T" * 7000, sync=True); os.rename(f"{m}/tmp", f"{m}/final")
    fd = os.open(f"{m}/mm", os.O_RDWR | os.O_CREAT, 0o600); os.ftruncate(fd, 8192)
    mp = mmap.mmap(fd, 8192); mp[:] = b"M" * 8192; mp.flush(); mp.close(); os.close(fd)
    syncdir()   # makes b, the rename and mm durable
    wr("a_nosync", b"A" * 10000)
    assert open(f"{m}/a_nosync", "rb").read() == b"A" * 10000, "reads see held data"
    assert os.stat(f"{m}/a_nosync").st_size == 10000
    wr("c_sync_nodirsync", b"C" * 3000, sync=True)
    wr("final", b"X" * 100)  # unsynced overwrite of the first 100 bytes of a durable file
    fd = os.open(f"{m}/mm", os.O_RDWR); os.pwrite(fd, b"Z" * 4096, 8192); os.close(fd)  # unsynced growth
    assert os.stat(f"{m}/mm").st_size == 12288
    os.truncate(f"{m}/b_sync_dirsync", 1000)
    open(f"{mnt}/.cutfs-ctl", "w").write("cut")
    subprocess.run(["umount", mnt]); p.wait(timeout=20)
    r = json.load(open(rep)); b = back + "/d"
    def get(n):
        try: return open(f"{b}/{n}", "rb").read()
        except FileNotFoundError: return None
    out = dict(keep=keep, strict=strict, a=None if get("a_nosync") is None else len(get("a_nosync")), b=None if get("b_sync_dirsync") is None else len(get("b_sync_dirsync")),
               final=(get("final") or b"")[:3], final_len=len(get("final") or b""), c=None if get("c_sync_nodirsync") is None else len(get("c_sync_nodirsync")),
               mm=len(get("mm") or b""), mm_head=(get("mm") or b"")[:2], held=r["held_pages"], kept=r["kept_pages"], dropped=r["dropped_pages"],
               undone=r["undone_ops"])
    print(out)
    return out

o = run(0.0, False)
assert o["a"] == 0, o   # lenient: created, data gone
assert o["b"] == 1000 and o["final"] == b"TTT" and o["final_len"] == 7000 and o["c"] == 3000 and o["mm"] == 8192 and o["mm_head"] == b"MM", o
o = run(0.0, True)
assert o["a"] is None and o["c"] is None, o  # strict: creates not made durable by a dir fsync are undone
assert o["b"] == 1000 and o["final"] == b"TTT" and o["mm"] == 8192, o
o = run(1.0, False)
assert o["a"] == 10000 and o["final"] == b"XXX" and o["mm"] == 12288, o  # keep 1: every held page written
print("selftest ok")
