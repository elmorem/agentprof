"""Clock discipline (spec §A.2 #3, §E.3, §G.5).

Every record carries a UTC wall-clock timestamp *and* a monotonic timestamp.

* ``mono_ns`` uses ``CLOCK_MONOTONIC``. On macOS this clock keeps counting while the
  machine sleeps (it is backed by ``mach_continuous_time``), and it is system-wide, so the
  job wrapper and the collector daemon produce comparable values. All durations are
  derived from it.
* ``awake_ns`` uses ``CLOCK_UPTIME_RAW`` on macOS, which *pauses* during sleep. Comparing the
  two deltas separates "the laptop slept" from "the collector stalled".
* ``ts_utc`` is used for joins and human display only, never for durations.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

_MONO_CLOCK = getattr(time, "CLOCK_MONOTONIC", None)
_AWAKE_CLOCK = getattr(time, "CLOCK_UPTIME_RAW", None)

NS_PER_S = 1_000_000_000


def mono_now() -> int:
    """System-wide monotonic nanoseconds (includes sleep on macOS)."""
    if _MONO_CLOCK is not None:
        return time.clock_gettime_ns(_MONO_CLOCK)
    return time.monotonic_ns()


def awake_now() -> int:
    """Monotonic nanoseconds that pause during system sleep where the OS supports it."""
    if _AWAKE_CLOCK is not None:
        return time.clock_gettime_ns(_AWAKE_CLOCK)
    return time.monotonic_ns()


def wall_ns() -> int:
    return time.time_ns()


def format_utc(epoch_ns: int) -> str:
    """Fixed-width ISO-8601 UTC string; lexicographic order == chronological order."""
    secs, rem = divmod(epoch_ns, NS_PER_S)
    dt = datetime.fromtimestamp(secs, tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{rem // 1000:06d}Z"


def utc_now() -> str:
    return format_utc(wall_ns())


def parse_utc(ts: str) -> float:
    """Parse a ts_utc string produced by :func:`format_utc` into epoch seconds."""
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return datetime.fromisoformat(ts).timestamp()


def utc_from_epoch(epoch_s: float) -> str:
    return format_utc(int(epoch_s * NS_PER_S))


@dataclass(frozen=True)
class ClockPair:
    ts_utc: str
    mono_ns: int
    wall_ns: int
    awake_ns: int

    @classmethod
    def now(cls) -> ClockPair:
        w = wall_ns()
        return cls(ts_utc=format_utc(w), mono_ns=mono_now(), wall_ns=w, awake_ns=awake_now())


@dataclass
class DriftDetector:
    """Detects sampling gaps (sleep/wake, stalls) and wall-clock adjustments per cycle.

    * gap: monotonic delta > ``gap_factor`` x the expected interval. Classified as
      ``sleep`` when most of the gap passed while the awake clock was paused,
      otherwise ``missed_cycles``. Gaps are recorded, never interpolated.
    * clock_adjustment: |wall delta - monotonic delta| > ``drift_threshold_s``. NTP slews
      and manual changes cannot be told apart, so both are recorded as one kind.
    """

    interval_s: float
    gap_factor: float = 2.0
    drift_threshold_s: float = 2.0
    _prev: ClockPair | None = field(default=None, repr=False)

    def check(self, cur: ClockPair) -> list[dict]:
        events: list[dict] = []
        prev = self._prev
        self._prev = cur
        if prev is None:
            return events
        mono_delta_s = (cur.mono_ns - prev.mono_ns) / NS_PER_S
        wall_delta_s = (cur.wall_ns - prev.wall_ns) / NS_PER_S
        awake_delta_s = (cur.awake_ns - prev.awake_ns) / NS_PER_S
        if mono_delta_s > self.gap_factor * self.interval_s:
            asleep_s = max(0.0, mono_delta_s - awake_delta_s)
            events.append(
                {
                    "kind": "gap",
                    "cause": "sleep" if asleep_s > mono_delta_s / 2 else "missed_cycles",
                    "gap_s": round(mono_delta_s, 3),
                    "asleep_s": round(asleep_s, 3),
                    "from_utc": prev.ts_utc,
                    "to_utc": cur.ts_utc,
                }
            )
        drift_s = wall_delta_s - mono_delta_s
        if abs(drift_s) > self.drift_threshold_s:
            events.append(
                {
                    "kind": "clock_adjustment",
                    "drift_s": round(drift_s, 3),
                    "from_utc": prev.ts_utc,
                    "to_utc": cur.ts_utc,
                }
            )
        return events
