"""Early warning for named system daemons that grow until the machine stalls.

``fseventsd`` (root) has twice grown for hours (to ~19 GB on one occasion, ~7.5 GB on
2026-11-18) until apps could no longer be opened and the Mac had to be restarted, while host
memory still looked healthy. Runaway detection records it as a leak, but nothing surfaced that
to the user. This watcher compares each watched daemon's size with a configured warning line
and reports crossings: a collector-log event, an entry in the status file, and (optionally) a
macOS notification. It observes only; it never signals or restarts anything.

State is per process identity (pid + start time), so a restarted daemon starts fresh.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from agentprof.config import WatchConfig
from agentprof.sampler.procs import ProcRecord

GIB = 1024**3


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


def notify_macos(title: str, message: str) -> None:
    """Post a Notification Center banner; never blocks the collector cycle."""

    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    script = f'display notification "{esc(message)}" with title "{esc(title)}"'
    subprocess.Popen(
        ["/usr/bin/osascript", "-e", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


class DaemonWatch:
    def __init__(
        self, cfg: WatchConfig, notify_fn: Callable[[str, str], None] | None = None
    ) -> None:
        self.warn = {name: int(gb * GIB) for name, gb in cfg.daemons.items() if gb > 0}
        self.step = max(1, int(cfg.renotify_step_gb * GIB))
        self.clear_ratio = cfg.clear_ratio
        self.notify_fn = (notify_fn or notify_macos) if cfg.notify else None
        self.state: dict[tuple[int, int], _Watched] = {}

    def observe(self, ts_utc: str, recs: Iterable[ProcRecord]) -> list[dict]:
        """Feed one *successful* system-process sample; returns events to log.

        ``recs`` holds only processes above the sampler's storage floor, so a watched daemon
        missing from it is small or gone: either way, any warning for it clears.
        """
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
        if self.notify_fn is not None:
            for e in events:
                if e["kind"] != "clear":
                    try:
                        self.notify_fn(e["title"], e["message"])
                    except Exception:
                        pass  # a missing banner must never cost the sample
        return events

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
                + ". If apps start to hang, `sudo killall "
                + w.name
                + "` is lighter than a reboot."
            )
        return {
            "kind": kind,
            "name": w.name,
            "pid": w.pid,
            "size_u64": w.size,
            "warn_u64": w.warn,
            "since_utc": w.since_utc,
            "title": title,
            "message": message,
        }

    def snapshot(self) -> dict[str, dict]:
        """Per watched name: its largest current process, for the status file."""
        out: dict[str, dict] = {
            name: {"seen": False, "warn_gb": _gb(warn)} for name, warn in self.warn.items()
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
