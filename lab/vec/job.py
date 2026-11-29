"""Run one lab command inside the machine's limits. Everything a scout runs goes through here.

    .venv/bin/python -I lab/vec/job.py <script.py> [args...]      (or any other command and its arguments)

- Two jobs at a time, machine-wide (the rest wait their turn).
- A job is killed when its memory footprint passes 2.5 GB, when it has run for 10 minutes, or when
  the system disk (where swap lives) drops under 4 GB free, whoever is filling it.
- No job starts while the system disk has under 8 GB free: it waits up to 10 minutes, then gives up.

Why: this 16 GB laptop is shared with other projects' benchmarks and lives in swap, and its system
disk has little room for swap to grow into. On 2026-11-27 nine scouts' scripts ran at once on top
of that, swap filled the disk and the machine went down.
"""
import ctypes, fcntl, os, shutil, signal, subprocess, sys, time

SLOTS, MAX_BYTES, MAX_SECONDS, START_DISK_GB, KILL_DISK_GB = 2, 2.5e9, 600, 8, 4
MAX_BYTES = float(os.environ.get("VEC_LAB_MAX_GB", MAX_BYTES / 1e9)) * 1e9  # for the one job that is known to need more
START_DISK_GB = float(os.environ.get("VEC_LAB_START_GB", START_DISK_GB))  # the same, for one job started with the disk a little short; the kill line stays
libproc = ctypes.CDLL("/usr/lib/libproc.dylib")


def footprint(pid):
    """Bytes the process holds, compressed and swapped pages included (what Activity Monitor shows)."""
    info = (ctypes.c_uint64 * 64)()  # rusage_info_v2: phys_footprint is the tenth 8-byte field
    return info[9] if libproc.proc_pid_rusage(pid, 2, ctypes.byref(info)) == 0 else 0


def disk_free():
    return shutil.disk_usage("/System/Volumes/Data").free / 1e9


def take(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    locks = [open(f"/tmp/vec-lab.{i}.lock", "w") for i in range(SLOTS)]
    while not any(take(f) for f in locks):  # a free slot
        time.sleep(0.5)
    waited = 0
    while disk_free() < START_DISK_GB:
        if waited >= 600:
            sys.exit(f"job.py: not started, the system disk has {disk_free():.1f} GB free (swap needs room). Do not retry in a loop; report it.")
        time.sleep(15)
        waited += 15
    python = sys.argv[1].endswith(".py") or sys.argv[1] == "/dev/stdin"  # anything else is run as the command it is
    child = subprocess.Popen([sys.executable, "-I", *sys.argv[1:]] if python else sys.argv[1:], env={**os.environ, "VEC_LAB_JOB": "1"})
    start = time.time()
    while child.poll() is None:
        time.sleep(1)
        used, ran = footprint(child.pid), time.time() - start
        if used > MAX_BYTES or ran > MAX_SECONDS or disk_free() < KILL_DISK_GB:
            child.send_signal(signal.SIGKILL)
            child.wait()
            sys.exit(f"job.py: killed after {ran:.0f} s at {used / 1e9:.1f} GB, system disk {disk_free():.1f} GB free (limits: {MAX_BYTES / 1e9} GB, {MAX_SECONDS} s, {KILL_DISK_GB} GB). Work in smaller chunks or on a sample.")
    sys.exit(child.returncode)


if __name__ == "__main__":
    main()
