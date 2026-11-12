"""Runaway-process detection: process groups that grow far beyond normal.

Two patterns seen on the target machine, neither visible to a limiter that only looks at a
command when it starts:

* **spike** - a group reaches ``spike_gb`` within ``spike_window_min`` of starting (e.g. a
  Python process using DuckDB, whose default memory limit is 80 % of RAM, reaching 60-68 GB
  in one to three minutes);
* **leak** - a group keeps growing over a long time (e.g. a ``pytest tests/unit`` run that
  grew to ~32 GB over 80 minutes and held macOS at "warning" until it was stopped).

A *group* is a root process plus its descendants of the same family (Python processes
count as one family, everything else is matched by exact name), so a pytest run and its
xdist workers are one group while the shell or Claude Code session above it is not. Group
size is the sum of ``phys_footprint`` - which, unlike RSS, includes compressed and swapped
memory; the leaking workers above had ~60 MB resident but ~13 GB of footprint.

The tracker only observes and records. It never signals or limits a process.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from agentprof.config import RunawayConfig
from agentprof.redact import hash_value
from agentprof.sampler.procs import PYTHON_NAME_RE, is_docker_vm
from agentprof.sampler.procs import ProcRecord as ProcRec

GIB = 1024**3
MIN_MEMBER_FOOTPRINT = 16 * 1024**2  # smaller processes cannot change a group's verdict
MAX_DEPTH = 32
# A group missing from samples for this long has ended. Not immediate: stored history (used
# by the backfill) holds idle processes only once a minute.
ABSENT_EXPIRE_S = 180.0
# Claude Code's process is named after its version (e.g. "2.1.307"), or "claude".
CLAUDE_NAME_RE = re.compile(r"^(\d+\.\d+\.\d+|claude)$")


@dataclass
class _Group:
    root_pid: int
    ctime_ns: int
    name: str
    boot_id: int | None
    first_ts: str
    first_epoch: float
    start_fp: int
    peak_fp: int
    peak_ts: str
    peak_epoch: float
    last_fp: int
    last_ts: str
    last_epoch: float
    small_epoch: float  # last sample at which the group was below half of spike_gb
    max_procs: int
    max_threads: int
    is_pytest: int | None
    kind: str | None = None
    flagged_ts: str | None = None
    label: str | None = None
    cwd_hash: str | None = None
    members: set[int] = field(default_factory=set)


def family(name: str | None) -> str:
    name = name or "?"
    return "python" if PYTHON_NAME_RE.match(name) else name


def group_procs(procs: list[ProcRec]) -> dict[tuple[int, int], dict]:
    """Sum footprints per root. Returns ``{(root_pid, root_ctime_ns): agg}``."""
    by_pid = {p.pid: p for p in procs}
    roots: dict[int, ProcRec] = {}
    out: dict[tuple[int, int], dict] = {}
    for p in procs:
        if not p.footprint or p.footprint < MIN_MEMBER_FOOTPRINT or is_docker_vm(p.name):
            continue
        root = roots.get(p.pid)
        if root is None:
            fam = family(p.name)
            cur = p
            for _ in range(MAX_DEPTH):
                parent = by_pid.get(cur.ppid)
                if parent is None or parent.pid == cur.pid or family(parent.name) != fam:
                    break
                cur = parent
            root = cur
            roots[p.pid] = root
        key = (root.pid, root.ctime_ns)
        agg = out.get(key)
        if agg is None:
            agg = out[key] = {"root": root, "footprint": 0, "n": 0, "threads": 0, "pids": set()}
        agg["footprint"] += p.footprint
        agg["n"] += 1
        agg["threads"] += p.threads or 0
        agg["pids"].add(p.pid)
    return out


def describe_cwd(path: str | None, home: str | None = None) -> str | None:
    """Last two components of a project path (``duxre/dash-agents-8``), never the full path."""
    if not path:
        return None
    home = home or os.path.expanduser("~")
    rel = os.path.relpath(path, home) if path.startswith(home + os.sep) else path
    parts = [p for p in rel.split(os.sep) if p]
    return "/".join(parts[-2:]) if parts else None


def psutil_label(root_pid: int, by_pid: dict[int, ProcRec]) -> tuple[str | None, str | None]:
    """Project folder of the Claude Code session that started the group (its nearest
    ``claude`` ancestor), else the root's own working directory."""
    import psutil

    target = root_pid
    cur = by_pid.get(root_pid)
    for _ in range(MAX_DEPTH):
        if cur is None:
            break
        if CLAUDE_NAME_RE.match(cur.name or ""):
            target = cur.pid
            break
        cur = by_pid.get(cur.ppid)
    for pid in (target, root_pid):
        try:
            cwd = psutil.Process(pid).cwd()
        except Exception:
            continue
        if cwd:
            return describe_cwd(cwd), hash_value(cwd)
    return None, None


class RunawayTracker:
    """Feed one call per process sample; returns rows to upsert into ``runaway``."""

    def __init__(
        self,
        cfg: RunawayConfig,
        *,
        source: str = "live",
        label_fn: Callable[[int, dict[int, ProcRec]], tuple[str | None, str | None]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.source = source
        self.label_fn = label_fn
        self.groups: dict[tuple[int, int], _Group] = {}

    def observe(
        self,
        ts_utc: str,
        epoch_s: float,
        boot_id: int | None,
        procs: list[ProcRec],
        pytest_pids: set[int] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Returns ``(rows, newly_flagged)``: rows for every flagged group seen this sample
        (to upsert), and the subset flagged for the first time (to log)."""
        c = self.cfg
        track_min = int(c.track_min_gb * GIB)
        current = group_procs(procs)
        by_pid = None
        rows: list[dict] = []
        new: list[dict] = []
        for key, agg in current.items():
            fp = agg["footprint"]
            g = self.groups.get(key)
            if g is None:
                if fp < track_min:
                    continue
                root = agg["root"]
                g = self.groups[key] = _Group(
                    root_pid=root.pid,
                    ctime_ns=root.ctime_ns,
                    name=root.name,
                    boot_id=boot_id,
                    first_ts=ts_utc,
                    first_epoch=epoch_s,
                    start_fp=fp,
                    peak_fp=fp,
                    peak_ts=ts_utc,
                    peak_epoch=epoch_s,
                    last_fp=fp,
                    last_ts=ts_utc,
                    last_epoch=epoch_s,
                    small_epoch=epoch_s,
                    max_procs=agg["n"],
                    max_threads=agg["threads"],
                    is_pytest=None if pytest_pids is None else int(bool(agg["pids"] & pytest_pids)),
                )
            g.last_fp, g.last_ts, g.last_epoch = fp, ts_utc, epoch_s
            # Trust a "small" reading only when the whole group is visible: stored history
            # (backfill) sometimes holds only some members of a group.
            if fp < c.spike_gb * GIB / 2 and agg["n"] >= g.max_procs:
                g.small_epoch = epoch_s
            if fp > g.peak_fp:
                g.peak_fp, g.peak_ts, g.peak_epoch = fp, ts_utc, epoch_s
            g.max_procs = max(g.max_procs, agg["n"])
            g.max_threads = max(g.max_threads, agg["threads"])
            if pytest_pids is not None and agg["pids"] & pytest_pids:
                g.is_pytest = 1
            if g.kind == "leak" and self._verdict(g, epoch_s) == "spike":
                g.kind = "spike"  # a slow climb that ends in a sudden jump: the jump matters
            if g.kind is None:
                g.kind = self._verdict(g, epoch_s)
                if g.kind is not None:
                    g.flagged_ts = ts_utc
                    if self.label_fn is not None:
                        if by_pid is None:
                            by_pid = {p.pid: p for p in procs}
                        try:
                            g.label, g.cwd_hash = self.label_fn(g.root_pid, by_pid)
                        except Exception:
                            pass
            if g.kind is not None:
                row = self._row(g)
                rows.append(row)
                if g.flagged_ts == ts_utc:
                    new.append(row)
        for key, g in list(self.groups.items()):
            if key not in current and epoch_s - g.last_epoch > ABSENT_EXPIRE_S:
                del self.groups[key]  # ended; its last row was written while it was alive
        return rows, new

    def _verdict(self, g: _Group, epoch_s: float) -> str | None:
        """Classify by how fast the group grew, not by how old its process is.

        *spike*: reached ``spike_gb`` either within ``spike_window_min`` of last being below
        half of it (a process can idle at 2 GB for an hour, then jump to 60 GB in a minute), or
        at an average of at least ``spike_rate_gb_per_min`` since it was first tracked (robust
        to the partial history the backfill sees), or reached ``fast_gb`` at an average of at
        least ``fast_rate_gb_per_min`` (big, fast and short-lived). *leak*: reached spike_gb
        more slowly, or has been tracked for ``leak_age_min`` while large and still growing.
        """
        c = self.cfg
        tracked_s = epoch_s - g.first_epoch  # time since the group first reached track_min
        if g.peak_fp >= c.spike_gb * GIB:
            climb_min = max((g.peak_epoch - g.first_epoch) / 60, 1 / 60)
            rate = (g.peak_fp - g.start_fp) / GIB / climb_min
            fast = (
                epoch_s - g.small_epoch <= c.spike_window_min * 60
                or rate >= c.spike_rate_gb_per_min
            )
            return "spike" if fast else "leak"
        if g.peak_fp >= c.fast_gb * GIB:
            climb_min = max((g.peak_epoch - g.first_epoch) / 60, 1 / 60)
            if (g.peak_fp - g.start_fp) / GIB / climb_min >= c.fast_rate_gb_per_min:
                return "spike"
        if (
            tracked_s >= c.leak_age_min * 60
            and g.last_fp >= c.leak_min_gb * GIB
            and g.last_fp - g.start_fp >= c.leak_growth_gb * GIB
        ):
            return "leak"
        return None

    def _row(self, g: _Group) -> dict:
        return {
            "boot_id": g.boot_id,
            "root_pid": g.root_pid,
            "root_ctime_ns": g.ctime_ns,
            "name": g.name,
            "kind": g.kind,
            "is_pytest": g.is_pytest,
            "label": g.label,
            "cwd_hash": g.cwd_hash,
            "first_seen_ts": g.first_ts,
            "flagged_ts": g.flagged_ts,
            "peak_ts": g.peak_ts,
            "last_seen_ts": g.last_ts,
            "start_footprint_u64": g.start_fp,
            "peak_footprint_u64": g.peak_fp,
            "last_footprint_u64": g.last_fp,
            "max_procs": g.max_procs,
            "max_threads": g.max_threads,
            "source": self.source,
        }
