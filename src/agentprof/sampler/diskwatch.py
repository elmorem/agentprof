"""Free-space lines for the data volume.

On 2026-12-04 the data volume reached 98% full (under 7 GB free): Docker's VM stopped, swap
could not grow and a backup stalled, while memory looked healthy. Nothing warned. This watcher
compares free space with three lines (warn > clean > urgent) and returns an event whenever the
level changes; the collector logs it, shows it in ``agentprof status`` and notifies. Starting
the cleanup that the clean and urgent levels call for is the collector's job (``cleanup.py``
does the work in its own process); nothing here has side effects.

A level clears only once free space is ``clear_margin_gb`` above its line, so a volume
hovering at a line does not flap. State is in memory: after a collector restart a volume
still below a line reports its level again.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from agentprof.config import DiskConfig

GIB = 1024**3
LEVELS = ("ok", "warn", "clean", "urgent")  # in order of severity

# Fixed log messages: the report groups collector-log warnings by message, so sizes go in detail.
MESSAGES = {
    "worse": "disk free space below a line",
    "better": "disk free space recovering",
    "clear": "disk free space back above warning line",
}


@dataclass(frozen=True)
class DiskReading:
    free_u64: int
    total_u64: int


def read_disk(path: str) -> DiskReading:
    """Free space available to this user (statvfs f_bavail), as ``df`` reports it."""
    st = os.statvfs(os.path.expanduser(path))
    return DiskReading(st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize)


def _gb(n: int | float) -> float:
    return round(n / GIB, 1)


class DiskWatch:
    def __init__(self, cfg: DiskConfig) -> None:
        self.cfg = cfg
        # Line (bytes) under which each level starts; config.load() keeps them ordered.
        self.lines = {
            "warn": int(cfg.warn_gb * GIB),
            "clean": int(cfg.clean_gb * GIB),
            "urgent": int(cfg.urgent_gb * GIB),
        }
        self.margin = int(max(cfg.clear_margin_gb, 0) * GIB)
        self.level = "ok"
        self.since_utc: str | None = None  # when the current non-ok level began
        self.last: DiskReading | None = None
        self.last_utc: str | None = None
        self._undo: tuple | None = None

    def level_for(self, free: int) -> str:
        """The level free space calls for, with hysteresis relative to the current level."""
        target = "ok"
        for name in ("warn", "clean", "urgent"):
            if free < self.lines[name]:
                target = name
        cur = LEVELS.index(self.level)
        if LEVELS.index(target) >= cur:
            return target
        # Improving: step down only past each line plus the margin.
        level = self.level
        while level != "ok" and free >= self.lines[level] + self.margin:
            level = LEVELS[LEVELS.index(level) - 1]
        return level

    def observe(self, ts_utc: str, reading: DiskReading) -> list[dict]:
        """Feed one reading; returns at most one event. Call ``commit()`` or ``rollback()``."""
        if self._undo is None:
            self._undo = (self.level, self.since_utc, self.last, self.last_utc)
        self.last, self.last_utc = reading, ts_utc
        new = self.level_for(reading.free_u64)
        if new == self.level:
            return []
        old, self.level = self.level, new
        if new == "ok":
            kind, self.since_utc = "clear", None
        elif LEVELS.index(new) > LEVELS.index(old):
            kind = "worse"
            if old == "ok":
                self.since_utc = ts_utc
        else:
            kind = "better"
        return [self._event(kind, old, new, reading)]

    def commit(self) -> None:
        self._undo = None

    def rollback(self) -> None:
        """Forget changes whose events were never stored, so they are reported again."""
        if self._undo is not None:
            self.level, self.since_utc, self.last, self.last_utc = self._undo
            self._undo = None

    def _event(self, kind: str, old: str, new: str, r: DiskReading) -> dict:
        free = _gb(r.free_u64)
        if kind == "clear":
            title = f"Disk space recovered: {free:.0f} GB free"
            message = f"Free space is back above the {self.cfg.warn_gb:.0f} GB warning line."
        elif new == "warn":
            title = f"Disk space low: {free:.0f} GB free"
            message = f"Under the {self.cfg.warn_gb:.0f} GB warning line."
            if self.cfg.auto_clean:
                message += f" Automatic cache cleanup starts under {self.cfg.clean_gb:.0f} GB."
        elif new == "clean":
            title = f"Disk space low: {free:.0f} GB free"
            message = f"Under the {self.cfg.clean_gb:.0f} GB line." + (
                " Caches that rebuild themselves are cleared automatically."
                if self.cfg.auto_clean
                else " Run `agentprof cleanup` to clear caches."
            )
        else:
            title = f"Disk almost full: {free:.0f} GB free"
            message = f"Under the {self.cfg.urgent_gb:.0f} GB line." + (
                " Caches are cleared automatically; `agentprof cleanup --worktrees` lists old"
                " worktrees."
                if self.cfg.auto_clean
                else " Run `agentprof cleanup` now."
            )
        return {
            "kind": kind,
            "log_message": MESSAGES[kind],
            "from_level": old,
            "level": new,
            "free_u64": r.free_u64,
            "total_u64": r.total_u64,
            "line_u64": self.lines.get(new),
            "since_utc": self.since_utc,
            "title": title,
            "message": message,
        }

    def snapshot(self) -> dict:
        """For the status file."""
        out: dict = {
            "level": self.level,
            "since_utc": self.since_utc,
            "warn_gb": self.cfg.warn_gb,
            "clean_gb": self.cfg.clean_gb,
            "urgent_gb": self.cfg.urgent_gb,
            "auto_clean": self.cfg.auto_clean,
        }
        if self.last is not None:
            out.update(
                free_gb=_gb(self.last.free_u64),
                total_gb=_gb(self.last.total_u64),
                read_utc=self.last_utc,
            )
        return out
