"""A process's memory footprint and CPU time on macOS, from `proc_pid_rusage(pid, RUSAGE_INFO_V4)`
(bitbm25 write-path plan, Task 5; R25's release row): the physical footprint now and the lifetime
maximum, as Activity Monitor's "Memory" and the kernel's high-water count them, and user plus system
CPU in nanoseconds. Reads another process of the same user (a backend) without stopping it.
"""

import ctypes
import ctypes.util

RUSAGE_INFO_V4 = 4

_FIELDS = ["ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins", "ri_wired_size", "ri_resident_size",
           "ri_phys_footprint", "ri_proc_start_abstime", "ri_proc_exit_abstime", "ri_child_user_time", "ri_child_system_time",
           "ri_child_pkg_idle_wkups", "ri_child_interrupt_wkups", "ri_child_pageins", "ri_child_elapsed_abstime", "ri_diskio_bytesread",
           "ri_diskio_byteswritten", "ri_cpu_time_qos_default", "ri_cpu_time_qos_maintenance", "ri_cpu_time_qos_background",
           "ri_cpu_time_qos_utility", "ri_cpu_time_qos_legacy", "ri_cpu_time_qos_user_initiated", "ri_cpu_time_qos_user_interactive",
           "ri_billed_system_time", "ri_serviced_system_time", "ri_logical_writes", "ri_lifetime_max_phys_footprint", "ri_instructions",
           "ri_cycles", "ri_billed_energy", "ri_serviced_energy", "ri_interval_max_phys_footprint", "ri_runnable_time"]


class RusageInfoV4(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [(f, ctypes.c_uint64) for f in _FIELDS]


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


_lib = ctypes.CDLL(ctypes.util.find_library("System") or "/usr/lib/libSystem.B.dylib", use_errno=True)
_lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(RusageInfoV4)]
_lib.proc_pid_rusage.restype = ctypes.c_int
_tb = _Timebase()
_lib.mach_timebase_info(ctypes.byref(_tb))


def rusage(pid: int) -> RusageInfoV4:
    info = RusageInfoV4()
    if _lib.proc_pid_rusage(pid, RUSAGE_INFO_V4, ctypes.byref(info)) != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"proc_pid_rusage({pid}) failed")
    return info


def footprint(pid: int) -> tuple[int, int]:
    """(ri_phys_footprint, ri_lifetime_max_phys_footprint) in bytes, proc_pid_rusage V4."""
    i = rusage(pid)
    return int(i.ri_phys_footprint), int(i.ri_lifetime_max_phys_footprint)


def cpu_ns(pid: int) -> int:
    """User plus system CPU time of `pid` in nanoseconds (mach absolute units converted)."""
    i = rusage(pid)
    return (int(i.ri_user_time) + int(i.ri_system_time)) * _tb.numer // _tb.denom
