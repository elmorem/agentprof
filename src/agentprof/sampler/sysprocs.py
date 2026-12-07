"""Processes owned by other users (root and system daemons): memory, unprivileged.

The main process sampler reads only the collector user's processes in detail, because macOS
denies ``proc_pid_rusage`` / task info for other users' processes. That left system daemons
invisible - e.g. ``fseventsd`` (root) growing to ~19 GB, saturating the machine for minutes
until it was restarted, while every agentprof view showed nothing. Two setuid tools can see
them:

* ``/bin/ps`` - resident size of every process; ~40 ms of CPU, run every ``interval_s``;
* ``/usr/bin/top`` - ``phys_footprint`` (Activity Monitor's "Memory", incl. compressed
  memory); ~1.7 s of CPU, so it runs only *escalated*: in the background, when some other
  user's process is resident above ``escalate_gb`` or the host reports memory pressure, at
  most every ``top_min_interval_s``. Pressure matters because a daemon whose memory has been
  compressed or swapped out shows a small RSS, so ``ps`` alone never escalates for it.

Rows are stored like other process samples (``pgid`` = -1, no job attribution) when large
enough, and passed to runaway detection. Observes only.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from agentprof.sampler.procs import ProcRecord

GIB = 1024**3
# ps reports elapsed time in whole seconds, so a start time derived from it moves by up to a
# second (more with clock adjustments) between samples. Within this window it is the same process.
START_JITTER_NS = 2_000_000_000
PS_CMD = ["/bin/ps", "-axo", "pid=,ppid=,uid=,rss=,etime=,comm="]
TOP_CMD = ["/usr/bin/top", "-l", "1", "-o", "mem", "-n", "25", "-stats", "pid,uid,mem"]
_ETIME_RE = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)$")
_MEM_RE = re.compile(r"^(\d+(?:\.\d+)?)([BKMGT])\+?$")
_UNIT = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def parse_etime(s: str) -> int | None:
    """``[[dd-]hh:]mm:ss`` -> seconds."""
    m = _ETIME_RE.match(s.strip())
    if not m:
        return None
    d, h, mi, se = (int(x) if x else 0 for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def parse_mem(s: str) -> int | None:
    """top's MEM column (``19G``, ``791M``, ``8070M+``) -> bytes."""
    m = _MEM_RE.match(s.strip())
    return int(float(m.group(1)) * _UNIT[m.group(2)]) if m else None


@dataclass
class SysProc:
    pid: int
    ppid: int
    uid: int
    rss: int
    ctime_ns: int
    name: str


def parse_ps(text: str, now_epoch: float, skip_uid: int) -> list[SysProc]:
    out = []
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid, ppid, uid, rss_kb = (int(x) for x in parts[:4])
        except ValueError:
            continue
        if uid == skip_uid:
            continue
        age = parse_etime(parts[4])
        if age is None:
            continue
        # Start time from elapsed time: whole seconds, so it jitters between calls; the
        # sampler keeps it stable per process (START_JITTER_NS).
        ctime_ns = round(now_epoch - age) * 1_000_000_000
        out.append(SysProc(pid, ppid, uid, rss_kb * 1024, ctime_ns, os.path.basename(parts[5])))
    return out


def parse_top(text: str) -> dict[int, int]:
    """``{pid: footprint bytes}`` from ``top -stats pid,uid,mem`` output."""
    out: dict[int, int] = {}
    header_seen = False
    for line in text.splitlines():
        parts = line.split()
        if parts[:3] == ["PID", "UID", "MEM"]:
            header_seen = True
            continue
        if header_seen and len(parts) >= 3 and parts[0].isdigit():
            mem = parse_mem(parts[2])
            if mem is not None:
                out[int(parts[0])] = mem
    return out


class SystemProcessSampler:
    def __init__(
        self,
        *,
        interval_s: float = 15.0,
        min_store_mb: float = 200.0,
        escalate_gb: float = 1.0,
        top_min_interval_s: float = 120.0,
        uid: int | None = None,
        escalate_names: dict[str, int] | None = None,
        run_ps: Callable[[], str] | None = None,
        start_top: Callable[[], subprocess.Popen] | None = None,
    ) -> None:
        self.interval_ns = int(interval_s * 1e9)
        self.min_store = int(min_store_mb * 1024**2)
        self.escalate = int(escalate_gb * GIB)
        # Per-name resident sizes that also trigger a footprint read: a watched daemon whose
        # memory is mostly compressed shows a small RSS but a large footprint.
        self.escalate_names = escalate_names or {}
        self.top_min_interval_ns = int(top_min_interval_s * 1e9)
        self.uid = os.getuid() if uid is None else uid
        self.run_ps = run_ps or (
            lambda: (
                subprocess.run(PS_CMD, capture_output=True, text=True, timeout=5, check=True).stdout
            )
        )
        self.start_top = start_top or (
            lambda: subprocess.Popen(
                TOP_CMD, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
            )
        )
        self.next_mono = 0
        self.top_proc: subprocess.Popen | None = None
        self.last_top_mono = -(10**18)
        self.footprints: dict[int, tuple[int, int]] = {}  # pid -> (ctime_ns, bytes) from top
        self.starts: dict[int, int] = {}  # pid -> the start time first derived for it
        self.failures = 0

    def due(self, mono_ns: int) -> bool:
        return mono_ns >= self.next_mono

    def _collect_top(self) -> dict[int, int]:
        """Result of a finished background ``top`` run (``{pid: footprint}``), else empty."""
        if self.top_proc is None or self.top_proc.poll() is None:
            return {}
        try:
            out, _ = self.top_proc.communicate(timeout=1)
            result = parse_top(out or "")
        except Exception:
            result = {}
            try:  # never leave a stuck top behind; it now also runs under memory pressure
                self.top_proc.kill()
                self.top_proc.wait(timeout=1)
            except Exception:
                pass
        self.top_proc = None
        return result

    def sample(
        self,
        ts_utc: str,
        mono_ns: int,
        now_epoch: float,
        host_id: str,
        boot_id: int,
        *,
        pressure: bool = False,
    ) -> tuple[list[dict], list[ProcRecord]]:
        """Returns ``(rows to store, records for runaway detection)``. ``pressure``: the host
        is at memory pressure warning or worse, which escalates to ``top`` on its own."""
        self.next_mono = mono_ns + self.interval_ns
        try:
            procs = parse_ps(self.run_ps(), now_epoch, self.uid)
        except Exception:
            self.failures += 1
            return [], []
        # Keep each process's identity stable: a start time within the jitter window of the one
        # first seen for this pid is that same process (a reused pid starts later than this).
        for p in procs:
            prev = self.starts.get(p.pid)
            if prev is not None and abs(p.ctime_ns - prev) <= START_JITTER_NS:
                p.ctime_ns = prev
        self.starts = {p.pid: p.ctime_ns for p in procs}
        by_pid = {p.pid: p for p in procs}

        for pid, fp in self._collect_top().items():
            p = by_pid.get(pid)
            if p is not None:
                self.footprints[pid] = (p.ctime_ns, fp)
        # Footprints are only valid for the same process identity; drop the rest.
        self.footprints = {
            pid: v
            for pid, v in self.footprints.items()
            if pid in by_pid and by_pid[pid].ctime_ns == v[0]
        }
        big = pressure or any(
            p.rss >= self.escalate or p.rss >= self.escalate_names.get(p.name, self.escalate)
            for p in procs
        )
        if (
            big
            and self.top_proc is None
            and mono_ns - self.last_top_mono >= self.top_min_interval_ns
        ):
            try:
                self.top_proc = self.start_top()
                self.last_top_mono = mono_ns
            except Exception:
                self.top_proc = None

        rows: list[dict] = []
        recs: list[ProcRecord] = []
        for p in procs:
            fp = self.footprints.get(p.pid, (0, None))[1]
            size = max(p.rss, fp or 0)
            if size < self.min_store:
                continue
            rows.append(
                {
                    "ts_utc": ts_utc,
                    "mono_ns": mono_ns,
                    "host_id": host_id,
                    "boot_id": boot_id,
                    "pid": p.pid,
                    "ctime_mono_ns": p.ctime_ns,
                    "ppid": p.ppid,
                    "pgid": -1,
                    "name": p.name,
                    "rss_u64": p.rss,
                    "phys_footprint_u64": fp,
                    "uss_sampled": 0,
                    "attribution": "none",
                }
            )
            recs.append(ProcRecord(p.pid, p.ppid, p.ctime_ns, p.name, size, None))
        return rows, recs
