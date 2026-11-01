"""Per-process ``phys_footprint`` on macOS via ``proc_pid_rusage`` (spec §B.2).

``phys_footprint`` is the value Activity Monitor shows as a process's "Memory". It is
readable without privileges for the caller's own processes, unlike USS, which needs
``task_for_pid`` and is denied by macOS for nearly every other process. One syscall per
process, so it is cheap enough to collect for every interesting process each cycle.
Returns ``None`` (absent) wherever unsupported.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import sys

_RUSAGE_INFO_V0 = 0


class _RusageInfoV0(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
    ]


_lib = None
if sys.platform == "darwin":
    try:
        _lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        _lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        _lib.proc_pid_rusage.restype = ctypes.c_int
    except (OSError, AttributeError):
        _lib = None


def available() -> bool:
    return _lib is not None


def phys_footprint(pid: int) -> int | None:
    if _lib is None:
        return None
    info = _RusageInfoV0()
    if _lib.proc_pid_rusage(pid, _RUSAGE_INFO_V0, ctypes.byref(info)) != 0:
        return None
    return int(info.ri_phys_footprint)
