"""Derived memory-pressure index (spec §A.2 #7, §B.1). A labeled heuristic.

macOS offers no unprivileged memory-pressure API to Python, so this index is *derived*
from four signals and must always be reported as ``pressure_index (derived, heuristic)``:

=====================  ========  ===================================================
signal                 weight    saturates (component = 1.0) at
=====================  ========  ===================================================
available-mem estimate 0.25      0 % available (0 at >= 50 % available)
compressor occupancy   0.20      40 % of physical memory held by the compressor
compression rate       0.25      100 MiB/s of pages compressed
swap activity (in+out) 0.30      20 MiB/s swapped
=====================  ========  ===================================================

Without ``vm_stat`` data only the available-memory component is used and the source is
downgraded to ``heuristic-available-only``.
"""

from __future__ import annotations

LABEL = "pressure_index (derived, heuristic)"
SOURCE_FULL = "heuristic"
SOURCE_DEGRADED = "heuristic-available-only"

W_AVAILABLE = 0.25
W_COMPRESSOR = 0.20
W_COMPRESS_RATE = 0.25
W_SWAP = 0.30

MIB = 1024 * 1024
COMPRESS_RATE_SAT = 100 * MIB
SWAP_RATE_SAT = 20 * MIB
COMPRESSOR_SHARE_SAT = 0.40


def _clamp(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def _delta(cur: dict, prev: dict | None, key: str) -> int | None:
    if prev is None or cur.get(key) is None or prev.get(key) is None:
        return None
    d = cur[key] - prev[key]
    return d if d >= 0 else None  # counter reset (reboot) -> unknown, never negative


def compute(cur: dict, prev: dict | None, interval_s: float | None, page_size: int | None):
    """Return ``(pressure_index 0..100 | None, source | None)`` for a host sample dict."""
    total = cur.get("mem_total_u64")
    avail = cur.get("mem_available_u64")
    if not total or avail is None:
        return None, None
    a = _clamp(1.0 - (avail / total) / 0.5)

    compressor = cur.get("compressor_bytes_u64")
    have_vmstat = compressor is not None
    if not have_vmstat:
        return round(100.0 * a, 2), SOURCE_DEGRADED

    c = _clamp((compressor / total) / COMPRESSOR_SHARE_SAT)
    r = s = 0.0
    if interval_s and interval_s > 0 and prev is not None:
        comp_pages = _delta(cur, prev, "compress_cum_u64")
        if comp_pages is not None and page_size:
            r = _clamp((comp_pages * page_size / interval_s) / COMPRESS_RATE_SAT)
        sin = _delta(cur, prev, "swapin_bytes_cum_u64")
        sout = _delta(cur, prev, "swapout_bytes_cum_u64")
        if sin is not None and sout is not None:
            s = _clamp(((sin + sout) / interval_s) / SWAP_RATE_SAT)
    idx = 100.0 * (W_AVAILABLE * a + W_COMPRESSOR * c + W_COMPRESS_RATE * r + W_SWAP * s)
    return round(idx, 2), SOURCE_FULL
