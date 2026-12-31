"""Escalating retry advice for guard refusals.

A guard that refuses a command because the machine is busy (memory pressure, CPU load,
too many concurrent runs) used to say "wait 60-120 seconds" every time. Agents retried
every half minute anyway, and on 2026-12-30 two sessions were refused 23 and 15 times in
about ten minutes while memory pressure was at warning; each retry added load.

``advice()`` keeps a small per-session record of recent refusals (one JSON file per
hashed session id under ``<home>/backoff``) and returns a wait that grows with each
refusal in the last 15 minutes, plus a line the guard prints to the agent.

Like ``gates.record`` it must never fail loudly: on any error it returns the old advice.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import time
from pathlib import Path

from agentprof import paths
from agentprof.redact import hash_value

# Refusals a session waits out: retrying sooner cannot succeed and only adds load.
WAITABLE_REASONS = ("concurrency", "memory_pressure", "other")
# Refusals counted towards the next wait. Not the same as `[limiter] backoff_window_min`, which
# is how long after a refusal the report still matches the session's next job to it.
WINDOW_S = 15 * 60
KEEP_S = 30 * 60  # history kept in the file
# Wait in seconds after the 1st, 2nd, 3rd, ... refusal in the window; the last value repeats.
SCHEDULE_S = (120, 180, 300, 300, 600)
DEFAULT_ADVICE = "Wait 60-120 seconds and retry."


def backoff_dir() -> Path:
    return paths.home() / "backoff"


def wait_for(count: int) -> int:
    """Seconds to wait after the ``count``-th refusal in the window (count >= 1)."""
    return SCHEDULE_S[min(max(count, 1), len(SCHEDULE_S)) - 1]


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def message(count: int, wait_s: int) -> str:
    minutes = max(1, math.ceil(wait_s / 60))
    unit = "minute" if minutes == 1 else "minutes"
    text = f"Wait {minutes} {unit} before retrying."
    if count >= 2:
        text += (
            f" This is this session's {_ordinal(count)} refusal in the last 15 minutes;"
            " retrying sooner only adds load."
        )
    return text


def _record(session_hash: str, now: float) -> int:
    """Add a refusal at ``now``; return how many fall in the last WINDOW_S seconds.

    Two refusals of one session at the same moment (parallel tool calls) are serialized by a
    lock on ``<hash>.lock`` so neither is lost; the write itself is an atomic replace.
    """
    d = backoff_dir()
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{session_hash}.json"
    with open(d / f"{session_hash}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            times = [float(t) for t in json.loads(f.read_text())]
        except (OSError, ValueError, TypeError):
            times = []
        times = [t for t in times if now - KEEP_S <= t <= now] + [now]
        tmp = d / f".{session_hash}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(times))
        tmp.replace(f)
    return sum(1 for t in times if now - t <= WINDOW_S)


def prune(now: float | None = None) -> int:
    """Remove state, lock and leftover temp files untouched for KEEP_S; return how many.

    Called from the collector's daily prune. A file this old holds no refusal that still
    counts, so removing it changes no advice.
    """
    d = backoff_dir()
    if not d.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - KEEP_S
    removed = 0
    for p in d.iterdir():
        with contextlib.suppress(OSError):
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
    return removed


def advice(reason: str, session: str | None, now: float | None = None) -> str:
    """The retry line for a refusal, or "" when waiting would not help (``-n``, ``--cov``)."""
    if reason not in WAITABLE_REASONS:
        return ""
    if not session:
        return message(1, wait_for(1))
    try:
        count = _record(hash_value(session), time.time() if now is None else now)
    except Exception:
        return DEFAULT_ADVICE
    return message(count, wait_for(count))
