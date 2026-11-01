"""Host-level sampler (spec §B.1).

Absent-vs-zero discipline: any metric that is unsupported or fails is stored as ``None``
(SQL NULL), never as 0.

Note on swap activity: on macOS ``psutil.swap_memory().sin/.sout`` are derived from the
kernel's *page-in/page-out* counters (file-backed paging), not swap. agentprof therefore
records swap activity from ``vm_stat`` ``Swapins``/``Swapouts`` x page size, and stores
page-ins/page-outs separately. psutil sin/sout is used only if ``vm_stat`` is unavailable
and is not macOS (where it is genuine swap).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable

import psutil

from agentprof.analysis import pressure
from agentprof.sampler import sysctl

_VMSTAT_HEADER_RE = re.compile(r"page size of (\d+) bytes")
_VMSTAT_LINE_RE = re.compile(r'^"?([^":]+)"?:\s+(\d+)\.?\s*$')
_SWAPUSAGE_RE = re.compile(
    r"total\s*=\s*([\d.]+)([KMGT]?)\s+used\s*=\s*([\d.]+)([KMGT]?)\s+free\s*=\s*([\d.]+)([KMGT]?)"
)
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def parse_vm_stat(text: str) -> dict[str, int]:
    """Parse ``vm_stat`` output -> {'page_size': n, 'Pages free': n, ...}."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        m = _VMSTAT_HEADER_RE.search(line)
        if m:
            out["page_size"] = int(m.group(1))
            continue
        m = _VMSTAT_LINE_RE.match(line.strip())
        if m:
            out[m.group(1).strip()] = int(m.group(2))
    return out


def parse_swapusage(text: str) -> tuple[int, int] | None:
    """Parse ``sysctl vm.swapusage`` -> (total_bytes, used_bytes)."""
    m = _SWAPUSAGE_RE.search(text)
    if not m:
        return None
    total = float(m.group(1)) * _UNITS[m.group(2)]
    used = float(m.group(3)) * _UNITS[m.group(4)]
    return int(total), int(used)


def _run(cmd: list[str], timeout: float = 3.0) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=True).stdout


class HostSampler:
    def __init__(
        self,
        *,
        run_cmd: Callable[[list[str]], str] | None = None,
        psutil_mod=psutil,
    ) -> None:
        self._run = run_cmd or _run
        self.ps = psutil_mod
        self.seq = 0
        self.failures: dict[str, int] = {}
        self._prev: dict | None = None
        self._prev_mono: int | None = None
        self.page_size: int | None = None
        self.vmstat_ok = sys.platform == "darwin"
        try:
            self.ps.cpu_percent(percpu=True)  # prime the delta-based counters
        except Exception:
            pass

    def _fail(self, what: str) -> None:
        self.failures[what] = self.failures.get(what, 0) + 1

    def sample(self, ts_utc: str, mono_ns: int, host_id: str) -> dict:
        self.seq += 1
        row: dict = {"ts_utc": ts_utc, "mono_ns": mono_ns, "seq": self.seq, "host_id": host_id}
        ps = self.ps
        try:
            row["boot_id"] = int(ps.boot_time())
        except Exception:
            self._fail("boot_time")
            row["boot_id"] = 0
        try:
            per = ps.cpu_percent(percpu=True)
            if per:
                row["cpu_percent"] = round(sum(per) / len(per), 2)
                row["cpu_percent_max_core"] = round(max(per), 2)
        except Exception:
            self._fail("cpu_percent")
        try:
            row["load1"], row["load5"], row["load15"] = os.getloadavg()
        except (OSError, AttributeError):
            self._fail("loadavg")
        try:
            vm = ps.virtual_memory()
            row["mem_total_u64"] = vm.total
            row["mem_available_u64"] = vm.available  # macOS: estimate (inactive + free)
            row["mem_free_u64"] = getattr(vm, "free", None)
            row["mem_active_u64"] = getattr(vm, "active", None)
            row["mem_inactive_u64"] = getattr(vm, "inactive", None)
            row["mem_wired_u64"] = getattr(vm, "wired", None)
        except Exception:
            self._fail("virtual_memory")

        swap_occ = None
        if sys.platform == "darwin":
            try:
                swap_occ = parse_swapusage(self._run(["sysctl", "vm.swapusage"]))
            except Exception:
                self._fail("swapusage")
        sw = None
        try:
            sw = ps.swap_memory()
            if swap_occ is None:
                swap_occ = (sw.total, sw.used)
        except Exception:
            self._fail("swap_memory")
        if swap_occ is not None:
            row["swap_total_u64"], row["swap_used_u64"] = swap_occ

        vms = self._vm_stat()
        if vms:
            page = vms.get("page_size") or self.page_size
            self.page_size = page
            if page:
                if "Pages occupied by compressor" in vms:
                    row["compressor_bytes_u64"] = vms["Pages occupied by compressor"] * page
                if "Swapins" in vms:
                    row["swapin_bytes_cum_u64"] = vms["Swapins"] * page
                if "Swapouts" in vms:
                    row["swapout_bytes_cum_u64"] = vms["Swapouts"] * page
            row["compress_cum_u64"] = vms.get("Compressions")
            row["decompress_cum_u64"] = vms.get("Decompressions")
            row["pagein_cum_u64"] = vms.get("Pageins")
            row["pageout_cum_u64"] = vms.get("Pageouts")
        elif sw is not None and sys.platform != "darwin":
            row["swapin_bytes_cum_u64"] = getattr(sw, "sin", None)
            row["swapout_bytes_cum_u64"] = getattr(sw, "sout", None)

        try:
            io = ps.disk_io_counters()
            if io is not None:
                row["disk_read_bytes_cum_u64"] = io.read_bytes
                row["disk_write_bytes_cum_u64"] = io.write_bytes
                row["disk_read_ms_cum_u64"] = getattr(io, "read_time", None)
                row["disk_write_ms_cum_u64"] = getattr(io, "write_time", None)
                row["disk_busy_available"] = 1 if hasattr(io, "busy_time") else 0
        except Exception:
            self._fail("disk_io_counters")
        row.setdefault("disk_busy_available", 0)
        row["os_pressure_level"] = sysctl.pressure_level() if sys.platform == "darwin" else None

        interval = None
        if self._prev_mono is not None:
            interval = (mono_ns - self._prev_mono) / 1e9
        prev = self._prev if (self._prev and self._prev.get("boot_id") == row["boot_id"]) else None
        row["pressure_index"], row["pressure_source"] = pressure.compute(
            row, prev, interval, self.page_size
        )
        self._prev, self._prev_mono = row, mono_ns
        return row

    def _vm_stat(self) -> dict[str, int] | None:
        if not self.vmstat_ok:
            return None
        try:
            return parse_vm_stat(self._run(["vm_stat"])) or None
        except Exception:
            self._fail("vm_stat")
            return None
