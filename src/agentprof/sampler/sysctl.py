"""Unprivileged integer sysctls via ``sysctlbyname`` (no subprocess per cycle).

Notably ``kern.memorystatus_vm_pressure_level``: macOS's own memory-pressure level
(1 = normal, 2 = warning, 4 = critical), readable without privileges. It is the OS-provided
counterpart to agentprof's derived ``pressure_index`` (spec §B.1 lists no such API; this
corrects that).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import sys

PRESSURE_LEVEL_NAMES = {1: "normal", 2: "warning", 4: "critical"}

_libc = None
if sys.platform == "darwin":
    try:
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or "/usr/lib/libSystem.B.dylib")
        _libc.sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        _libc.sysctlbyname.restype = ctypes.c_int
    except (OSError, AttributeError):
        _libc = None


def get_int(name: str) -> int | None:
    """Read an int/long sysctl; None when unsupported or on error (absent, never zero)."""
    if _libc is None:
        return None
    buf = ctypes.c_int64(0)
    size = ctypes.c_size_t(ctypes.sizeof(buf))
    if _libc.sysctlbyname(name.encode(), ctypes.byref(buf), ctypes.byref(size), None, 0) != 0:
        return None
    if size.value == 4:
        return ctypes.c_int32(buf.value & 0xFFFFFFFF).value
    return int(buf.value)


def pressure_level() -> int | None:
    return get_int("kern.memorystatus_vm_pressure_level")
