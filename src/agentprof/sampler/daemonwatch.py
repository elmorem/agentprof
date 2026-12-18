"""Early warning for named system daemons that grow until the machine stalls.

``fseventsd`` (root) has twice grown for hours (to ~19 GB on one occasion, ~7.5 GB on
2026-11-18) until apps could no longer be opened and the Mac had to be restarted, while host
memory still looked healthy. Runaway detection records it as a leak, but nothing surfaced that
to the user. This watcher compares each watched daemon's size with a configured warning line
and returns crossing events; the collector logs them, puts a snapshot in the status file and
(optionally) posts a macOS notification after the cycle commits. Nothing here has side effects,
and nothing ever signals or restarts a process.

State is per process identity (pid + start time), so a restarted daemon starts fresh. It lives
in memory only: after a collector restart, a daemon still over its line warns again.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Iterable
from dataclasses import dataclass

from agentprof.config import WatchConfig
from agentprof.sampler.procs import ProcRecord

GIB = 1024**3

# Fixed log messages: the report groups collector-log warnings by message, so sizes go in detail.
MESSAGES = {
    "warn": "daemon over warning line",
    "worse": "daemon still growing over warning line",
    "clear": "daemon back below warning line",
}


@dataclass
class _Watched:
    name: str
    pid: int
    ctime_ns: int
    size: int
    warn: int
    over: bool = False
    since_utc: str | None = None  # when it last crossed the warning line
    alerted_size: int = 0  # size at the last warn/worse alert


def _gb(n: int) -> float:
    return round(n / GIB, 2)


class DaemonWatch:
    def __init__(self, cfg: WatchConfig, floor_mb: float = 200.0) -> None:
        # config.load() validates these; the guards keep a hand-built config from flapping.
        self.warn = {name: int(gb * GIB) for name, gb in cfg.daemons.items() if gb > 0}
        self.step = int(max(cfg.renotify_step_gb, 0.25) * GIB)
        self.clear_ratio = cfg.clear_ratio if 0 < cfg.clear_ratio < 1 else 0.8
        self.floor_gb = round(floor_mb / 1024, 2)
        self.state: dict[tuple[int, int], _Watched] = {}
        self._undo: dict[tuple[int, int], _Watched] | None = None
        # time.monotonic() of the last good reading, so a user of the snapshot can tell a
        # current size from one left over while system sampling fails
        self.last_observed: float | None = None

    def escalate_bytes(self, fraction: float = 0.25) -> dict[str, int]:
        """Resident size per watched name at which the sampler should also read footprint."""
        return {name: int(warn * fraction) for name, warn in self.warn.items()}

    def observe(self, ts_utc: str, recs: Iterable[ProcRecord]) -> list[dict]:
        """Feed one *successful* system-process sample; returns events to log.

        ``recs`` holds only processes above the sampler's storage floor, so a watched daemon
        missing from it is small or gone: either way, any warning for it clears. Call
        ``commit()`` once the events are stored, or ``rollback()`` if they were not.
        """
        if self._undo is None:
            self._undo = copy.deepcopy(self.state)
        self.last_observed = time.monotonic()
        seen: set[tuple[int, int]] = set()
        events: list[dict] = []
        for r in recs:
            warn = self.warn.get(r.name)
            if warn is None or r.footprint is None:
                continue
            key = (r.pid, r.ctime_ns)
            seen.add(key)
            w = self.state.get(key)
            if w is None:
                w = self.state[key] = _Watched(r.name, r.pid, r.ctime_ns, r.footprint, warn)
            w.size = r.footprint
            if not w.over and w.size >= warn:
                w.over, w.since_utc, w.alerted_size = True, ts_utc, w.size
                events.append(self._event("warn", w))
            elif w.over and w.size >= w.alerted_size + self.step:
                w.alerted_size = w.size
                events.append(self._event("worse", w))
            elif w.over and w.size < warn * self.clear_ratio:
                w.over, w.since_utc = False, None
                events.append(self._event("clear", w))
        for key in list(self.state):
            if key not in seen:
                w = self.state.pop(key)
                if w.over:
                    w.size = 0
                    events.append(self._event("clear", w))
        return events

    def commit(self) -> None:
        self._undo = None

    def rollback(self) -> None:
        """Forget state changes whose events were never stored, so they are reported again."""
        if self._undo is not None:
            self.state, self._undo = self._undo, None

    def _event(self, kind: str, w: _Watched) -> dict:
        warn_gb = _gb(w.warn)
        if kind == "clear":
            title = f"{w.name} is back below its warning line"
            message = f"{w.name} (pid {w.pid}) is now under {warn_gb * self.clear_ratio:.1f} GB."
        else:
            title = f"{w.name} is using {_gb(w.size):.1f} GB"
            message = (
                f"{w.name} (pid {w.pid}) passed its {warn_gb:.1f} GB warning line"
                + (" and is still growing" if kind == "worse" else "")
                + f". If apps start to hang, `sudo killall {w.name}` is lighter than a reboot."
            )
        return {
            "kind": kind,
            "log_message": MESSAGES[kind],
            "name": w.name,
            "pid": w.pid,
            "ctime_ns": w.ctime_ns,
            "size_u64": w.size,
            "warn_u64": w.warn,
            "since_utc": w.since_utc,
            "title": title,
            "message": message,
        }

    def snapshot(self) -> dict[str, dict]:
        """Per watched name: its largest current process, for the status file."""
        out: dict[str, dict] = {
            name: {"seen": False, "warn_gb": _gb(warn), "floor_gb": self.floor_gb}
            for name, warn in self.warn.items()
        }
        for w in sorted(self.state.values(), key=lambda w: w.size):
            out[w.name] = {
                "seen": True,
                "pid": w.pid,
                "gb": _gb(w.size),
                "warn_gb": _gb(w.warn),
                "over": w.over,
                "since_utc": w.since_utc,
            }
        return out
