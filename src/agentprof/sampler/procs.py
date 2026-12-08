"""Process-table sampler with job attribution (spec §B.2, §D.4).

* Identity is ``(pid, create_time)`` - immune to PID reuse. ``ctime_mono_ns`` stores
  psutil's ``create_time()`` in integer nanoseconds (a stable per-process value).
* Only processes owned by the collector's user are walked in detail; other users'
  processes are counted but appear only in host aggregates.
* Full rows are stored only for *interesting* processes (CPU or RSS over thresholds,
  attributed to a job, or a Docker VM/backend process); others are counted.
* Attribution: process in an active job's pgid -> ``pgid``; otherwise a descendant of a
  job's leader (walking ppid links seen this cycle) -> ``descendant-walk``. Either way the
  process must have been created no earlier than the job request (PID-reuse guard).
* USS (``memory_footprint()`` on psutil >= 8, ``memory_full_info()`` before) is costly:
  attempted every ``uss_every_n`` cycles for interesting processes only; failures counted.
* Per-process disk I/O does not exist on macOS and is never recorded (absent, not zero).
"""

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import psutil

from agentprof import clock
from agentprof.redact import hash_value, redact_cmdline
from agentprof.sampler import footprint

_ATTRS = [
    "pid",
    "ppid",
    "name",
    "create_time",
    "status",
    "num_threads",
    "cpu_times",
    "memory_info",
    "uids",
]

# Heuristic (name match) for the Docker Desktop / OrbStack / Colima VM and backends.
DOCKER_VM_RE = re.compile(
    r"^(com\.docker\.|docker desktop|docker-desktop|vpnkit|qemu-system|vfkit|"
    r"virtualization|com\.apple\.virtualization\.virtualmachine|orbstack|limactl|colima|krunvm)",
    re.IGNORECASE,
)

PID_REUSE_TOLERANCE_S = 1.0

# Same rule as ~/.claude/hooks/pytest-guard.sh: a Python process whose argv runs pytest
# (`.../bin/pytest` or `-m pytest`); the agentprof wrapper is excluded.
PYTEST_ARGV_RE = re.compile(r"(bin/pytest|-m pytest)( |$)")
PYTHON_NAME_RE = re.compile(r"^[Pp]ython[0-9.]*$")
MAX_WALK_DEPTH = 32


def is_docker_vm(name: str | None) -> bool:
    """Heuristic: does this process name look like the Docker VM or its backend?"""
    return bool(name) and bool(DOCKER_VM_RE.match(name))


@dataclass
class ActiveJob:
    job_id: str
    pgid: int
    requested_epoch: float


@dataclass
class ProcCycleStats:
    n_seen: int = 0
    n_own: int = 0
    n_interesting: int = 0
    n_stored: int = 0
    uss_attempted: int = 0
    uss_success: int = 0
    access_denied: int = 0
    vanished: int = 0
    pytest_runs: int = 0
    pytest_workers: int = 0
    # Where the walk ran out of its time budget: None (complete), "walk" (the process list
    # itself is partial: counts, pytest numbers and runaway groups are unreliable) or "rows"
    # (every process was seen, but not every interesting one was stored).
    truncated_phase: str | None = None
    # Every own process this cycle, for runaway-group detection (not stored as-is).
    procs: list = field(default_factory=list)
    pytest_pids: set = field(default_factory=set)

    @property
    def truncated(self) -> bool:
        return self.truncated_phase is not None


@dataclass(frozen=True)
class ProcRecord:
    pid: int
    ppid: int
    ctime_ns: int  # create time, epoch nanoseconds
    name: str
    footprint: int | None
    threads: int | None = None


class _Info(dict):
    """Minimal stand-in for psutil's ``proc.info`` dict."""


class _CpuTimes:
    __slots__ = ("system", "user")

    def __init__(self, user: float, system: float) -> None:
        self.user, self.system = user, system


class _MemInfo:
    __slots__ = ("rss", "vms")

    def __init__(self, rss: int, vms: int) -> None:
        self.rss, self.vms = rss, vms


class _Uids:
    __slots__ = ("real",)

    def __init__(self, real: int) -> None:
        self.real = real


class FastMacWalker:
    """Process walk via psutil's macOS C extension, ~3x faster than ``process_iter``.

    psutil's private ``cext.proc_kinfo_oneshot`` / ``proc_pidtaskinfo_oneshot`` avoid
    building a ``Process`` object per pid. Because this is private API, :meth:`create`
    cross-checks its output against psutil's public API for the current process and
    returns ``None`` (caller falls back to ``process_iter``) on any mismatch.
    """

    def __init__(self, cext, statuses: dict, uid: int) -> None:
        self.cext = cext
        self.statuses = statuses
        self.uid = uid
        self._names: dict[tuple[int, float], str] = {}

    def _full_name(self, pid: int, ctime: float, short: str) -> str:
        """The kernel's p_comm is truncated to 16 chars; extend it from argv[0] the way
        psutil's public ``Process.name()`` does. Cached per process identity."""
        key = (pid, ctime)
        name = self._names.get(key)
        if name is None:
            name = short
            try:
                argv = self.cext.proc_cmdline(pid)
                if argv:
                    ext = os.path.basename(argv[0])
                    if ext.startswith(short):
                        name = ext
            except Exception:
                pass
            if len(self._names) > 20_000:
                self._names.clear()
            self._names[key] = name
        return name

    @classmethod
    def create(cls, psutil_mod, uid: int) -> FastMacWalker | None:
        try:
            from psutil import _psosx  # type: ignore[attr-defined]

            cext = _psosx.cext
            walker = cls(cext, dict(getattr(_psosx, "PROC_STATUSES", {})), uid)
            me = psutil_mod.Process(os.getpid())
            k = cext.proc_kinfo_oneshot(me.pid)
            t = cext.proc_pidtaskinfo_oneshot(me.pid)
            ok = (
                len(k) >= 11
                and len(t) >= 7
                and k[0] == me.ppid()
                and k[1] == me.uids().real
                and abs(k[8] - me.create_time()) < 1.0
                and k[10] == me.name()
                and t[6] == me.num_threads()
                and abs(t[2] - me.memory_info().rss) < 64 * 1024 * 1024
                and abs((t[0] + t[1]) - sum(me.cpu_times()[:2])) < 5.0
            )
            return walker if ok else None
        except Exception:
            return None

    def iter(self, start_pid: int = 0):
        """Yield ``(pid, info)`` in pid order from ``start_pid``, wrapping around; other
        users' processes get only identity fields."""
        cext = self.cext
        for pid in rotate_from(sorted(cext.pids()), start_pid, key=lambda p: p):
            try:
                k = cext.proc_kinfo_oneshot(pid)
            except Exception:
                continue
            info = _Info(
                pid=pid,
                ppid=k[0],
                uids=_Uids(k[1]),
                create_time=k[8],
                status=self.statuses.get(k[9], "?"),
                name=k[10],
            )
            if k[1] == self.uid:
                if len(k[10]) >= 15:
                    info["name"] = self._full_name(pid, k[8], k[10])
                try:
                    t = cext.proc_pidtaskinfo_oneshot(pid)
                    info["cpu_times"] = _CpuTimes(t[0], t[1])
                    info["memory_info"] = _MemInfo(t[2], t[3])
                    info["num_threads"] = t[6]
                except Exception:
                    pass
            yield pid, info


class ProcessSampler:
    def __init__(
        self,
        *,
        min_cpu_percent: float = 1.0,
        min_rss_mb: float = 200.0,
        uss_every_n: int = 3,
        idle_every_n: int = 12,
        store_cmdline: bool = False,
        redact_patterns: list[str] | None = None,
        psutil_mod=psutil,
        getpgid: Callable[[int], int] = os.getpgid,
        uid: int | None = None,
        fast_path: bool = True,
        footprint_fn: Callable[[int], int | None] = footprint.phys_footprint,
        budget_s: float | None = None,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ps = psutil_mod
        # Under heavy swapping every call can page-fault; on 2026-12-05 one walk took 202 s and
        # the next never finished, so the host samples of the final minutes were never written.
        self.budget_s = budget_s if budget_s and budget_s > 0 else None
        self.mono_fn = mono_fn
        # After a walk is cut short the next one starts where it stopped, so a sustained stall
        # does not skip the same (highest, newest) pids every cycle.
        self._resume_pid = 0
        self.footprint_fn = footprint_fn
        self.getpgid = getpgid
        self.min_cpu = min_cpu_percent
        self.min_rss = int(min_rss_mb * 1024 * 1024)
        self.uss_every_n = max(1, int(uss_every_n))
        self.idle_every_n = max(1, int(idle_every_n))
        self.store_cmdline = store_cmdline
        self.redact_patterns = redact_patterns or []
        self.uid = os.getuid() if uid is None else uid
        self.cycle = 0
        self._prev_cpu: dict[tuple[int, int], tuple[float, int]] = {}
        self._exe_hash: dict[tuple[int, int], str | None] = {}
        self._uss_denied: set[tuple[int, int]] = set()
        self._prev_stored: set[tuple[int, int]] = set()
        self._argv: dict[tuple[int, int], str | None] = {}
        self.home = os.path.expanduser("~")
        self.fast = (
            FastMacWalker.create(psutil_mod, self.uid)
            if (fast_path and sys.platform == "darwin")
            else None
        )
        self.walker_name = "fast-cext" if self.fast else "process_iter"

    def _entries(self):
        start = self._resume_pid
        if self.fast is not None:
            yield from self.fast.iter(start)
            return
        procs = self.ps.process_iter(_ATTRS, ad_value=None)
        if start:
            procs = rotate_from(sorted(procs, key=lambda p: p.pid), start, key=lambda p: p.pid)
        for proc in procs:
            yield proc.pid, proc.info

    def sample(
        self,
        ts_utc: str,
        mono_ns: int,
        host_id: str,
        boot_id: int,
        jobs: list[ActiveJob],
    ) -> tuple[list[dict], ProcCycleStats]:
        self.cycle += 1
        stats = ProcCycleStats()
        deadline = self.mono_fn() + self.budget_s if self.budget_s else None
        do_uss = self.cycle % self.uss_every_n == 0
        do_idle = self.cycle % self.idle_every_n == 0
        by_pgid = {j.pgid: j for j in jobs}
        leaders = {j.pgid: j for j in jobs}  # the job's child is its group leader

        seen: list[tuple] = []  # (info, ident, pgid, footprint)
        pytest_pids: set[int] = set()
        python_children: list[int] = []  # ppids of non-pytest python processes
        parent: dict[int, int] = {}
        ctime_of: dict[int, float] = {}
        last_pid = None
        for pid, info in self._entries():
            if deadline is not None and self.mono_fn() > deadline:
                stats.truncated_phase = "walk"
                break
            last_pid = pid
            stats.n_seen += 1
            ct = info.get("create_time")
            if pid is None or ct is None:
                stats.vanished += 1
                continue
            parent[pid] = info.get("ppid") or 0
            ctime_of[pid] = ct
            uids = info.get("uids")
            if uids is not None and uids.real != self.uid:
                continue
            if uids is None and info.get("cpu_times") is None:
                stats.access_denied += 1
                continue
            stats.n_own += 1
            try:
                pgid = self.getpgid(pid)
            except (ProcessLookupError, PermissionError, OSError):
                pgid = -1
            ident = (pid, int(ct * 1e9))
            # Footprint for every own process (~1.4 ms for ~600 processes): a process whose
            # memory is mostly compressed or swapped has a small RSS but a large footprint,
            # and would otherwise be invisible.
            fp = self.footprint_fn(pid)
            seen.append((info, ident, pgid, fp))
            mem = info.get("memory_info")
            stats.procs.append(
                ProcRecord(
                    pid=pid,
                    ppid=info.get("ppid") or 0,
                    ctime_ns=ident[1],
                    name=info.get("name") or "?",
                    footprint=fp if fp is not None else (mem.rss if mem is not None else None),
                    threads=info.get("num_threads"),
                )
            )
            if PYTHON_NAME_RE.match(info.get("name") or ""):
                argv = self._python_argv(pid, ident)
                if argv and PYTEST_ARGV_RE.search(argv) and "agentprof run" not in argv:
                    pytest_pids.add(pid)
                else:
                    python_children.append(info.get("ppid") or 0)

        if stats.truncated_phase == "walk":
            self._resume_pid = (last_pid + 1) if last_pid is not None else self._resume_pid
        else:
            self._resume_pid = 0
        stats.pytest_runs = len(pytest_pids)
        stats.pytest_pids = pytest_pids
        stats.pytest_workers = sum(1 for ppid in python_children if ppid in pytest_pids)

        rows: list[dict] = []
        live: set[tuple[int, int]] = set()
        for info, ident, pgid, fp in seen:
            if deadline is not None and self.mono_fn() > deadline:
                stats.truncated_phase = stats.truncated_phase or "rows"
                break
            live.add(ident)
            pid, ctime_ns = ident
            ct_epoch = ctime_ns / 1e9
            job_id, attribution = None, "none"
            job = by_pgid.get(pgid)
            if job is not None and ct_epoch >= job.requested_epoch - PID_REUSE_TOLERANCE_S:
                job_id, attribution = job.job_id, "pgid"
            elif leaders:
                job = self._walk(pid, parent, ctime_of, leaders)
                if job is not None and ct_epoch >= job.requested_epoch - PID_REUSE_TOLERANCE_S:
                    job_id, attribution = job.job_id, "descendant-walk"

            cpu = info.get("cpu_times")
            mem = info.get("memory_info")
            cpu_total = (cpu.user + cpu.system) if cpu is not None else None
            cpu_pct = None
            if cpu_total is not None:
                prev = self._prev_cpu.get(ident)
                if prev is not None and mono_ns > prev[1]:
                    cpu_pct = 100.0 * (cpu_total - prev[0]) / ((mono_ns - prev[1]) / 1e9)
                self._prev_cpu[ident] = (cpu_total, mono_ns)
            rss = mem.rss if mem is not None else None
            name = info.get("name")
            active = job_id is not None or (cpu_pct is not None and cpu_pct >= self.min_cpu)
            resident = (
                (rss is not None and rss >= self.min_rss)
                or (fp is not None and fp >= self.min_rss)
                or is_docker_vm(name)
            )
            if not (active or resident):
                continue
            stats.n_interesting += 1
            if not active and not do_idle and ident in self._prev_stored:
                # Idle-but-large: still read every cycle (CPU deltas, attribution), but
                # stored only every `idle_every_n` cycles to bound DB growth. A process is
                # always stored the first time it is seen and whenever it becomes active.
                continue
            self._prev_stored.add(ident)
            stats.n_stored += 1
            proc = self._proc(pid, ident)
            row = {
                "ts_utc": ts_utc,
                "mono_ns": mono_ns,
                "host_id": host_id,
                "boot_id": boot_id,
                "pid": pid,
                "ctime_mono_ns": ctime_ns,
                "ppid": info.get("ppid"),
                "pgid": pgid,
                "name": name,
                "exe_hash": self._exe(proc, ident),
                "cmdline_redacted": self._cmdline(proc),
                "state": info.get("status"),
                "cpu_user_s": cpu.user if cpu is not None else None,
                "cpu_system_s": cpu.system if cpu is not None else None,
                "rss_u64": rss,
                "vms_u64": mem.vms if mem is not None else None,
                "uss_u64": None,
                "uss_sampled": 0,
                "phys_footprint_u64": fp,
                "num_threads": info.get("num_threads"),
                "job_id": job_id,
                "attribution": attribution,
            }
            if do_uss and ident not in self._uss_denied:
                stats.uss_attempted += 1
                uss = self._uss(proc)
                if uss is not None:
                    row["uss_u64"], row["uss_sampled"] = uss, 1
                    stats.uss_success += 1
                else:
                    self._uss_denied.add(ident)  # macOS denies task_for_pid; don't retry
            rows.append(row)

        if stats.truncated:
            # `live` is incomplete: forgetting now would drop state for processes not reached.
            return rows, stats
        # Forget identities that are gone (bounded memory over a week-long run).
        for ident in [k for k in self._prev_cpu if k not in live]:
            del self._prev_cpu[ident]
        for ident in [k for k in self._exe_hash if k not in live]:
            del self._exe_hash[ident]
        self._uss_denied &= live
        self._prev_stored &= live
        for ident in [k for k in self._argv if k not in live]:
            del self._argv[ident]
        return rows, stats

    def cmdline_of(self, pid: int) -> list[str] | None:
        """A process's argv, read now (not cached). For pile-up labels, which keep only the
        command words; never stored as-is."""
        try:
            if self.fast is not None:
                return list(self.fast.cext.proc_cmdline(pid)) or None
            return self.ps.Process(pid).cmdline() or None
        except Exception:
            return None

    def _python_argv(self, pid: int, ident: tuple[int, int]) -> str | None:
        """Joined argv of a Python process, cached per identity. Used only for the pytest
        pattern test; never stored."""
        if ident in self._argv:
            return self._argv[ident]
        argv = None
        try:
            if self.fast is not None:
                parts = self.fast.cext.proc_cmdline(pid)
            else:
                parts = self.ps.Process(pid).cmdline()
            argv = " ".join(parts) if parts else None
        except Exception:
            argv = None
        self._argv[ident] = argv
        return argv

    def _proc(self, pid: int, ident: tuple[int, int]):
        """psutil.Process for detail calls; None if the pid was reused or vanished."""
        try:
            proc = self.ps.Process(pid)
            if abs(proc.create_time() - ident[1] / 1e9) > 0.01:
                return None
            return proc
        except Exception:
            return None

    @staticmethod
    def _walk(pid: int, parent: dict[int, int], ctime_of: dict[int, float], leaders: dict):
        cur = parent.get(pid)
        for _ in range(MAX_WALK_DEPTH):
            if not cur or cur <= 1:
                return None
            job = leaders.get(cur)
            if job is not None:
                # The ancestor must itself post-date the job request, or it is a reused pid.
                ct = ctime_of.get(cur)
                if ct is not None and ct >= job.requested_epoch - PID_REUSE_TOLERANCE_S:
                    return job
                return None
            cur = parent.get(cur)
        return None

    def _exe(self, proc, ident) -> str | None:
        if ident in self._exe_hash:
            return self._exe_hash[ident]
        if proc is None:
            return None
        try:
            exe = proc.exe()
            value = hash_value(exe) if exe else None
        except Exception:
            value = None
        self._exe_hash[ident] = value
        return value

    def _cmdline(self, proc) -> str | None:
        if not self.store_cmdline or proc is None:
            return None
        try:
            return redact_cmdline(
                proc.cmdline(), True, home=self.home, extra_patterns=self.redact_patterns
            )
        except Exception:
            return None

    @staticmethod
    def _uss(proc) -> int | None:
        if proc is None:
            return None
        try:
            if hasattr(proc, "memory_footprint"):
                return int(proc.memory_footprint().uss)
            return int(proc.memory_full_info().uss)
        except Exception:
            return None


def rotate_from(items: list, start, *, key) -> list:
    """``items`` (sorted by ``key``) starting at the first with ``key >= start``, wrapping."""
    if not start:
        return list(items)
    i = next((n for n, it in enumerate(items) if key(it) >= start), len(items))
    return list(items[i:]) + list(items[:i])


def active_jobs_from_rows(rows) -> list[ActiveJob]:
    out = []
    for r in rows:
        try:
            req = clock.parse_utc(r["requested_ts_utc"] or r["started_ts_utc"])
        except Exception:
            continue
        out.append(ActiveJob(job_id=r["job_id"], pgid=int(r["pgid"]), requested_epoch=req))
    return out
