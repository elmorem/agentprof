"""Join job windows with samples; coverage and confidence (spec §D.4, §G.1, §G.5).

Clock discipline: durations come from ``mono_ns`` deltas; joins and display use ``ts_utc``.
Counter deltas are only taken between consecutive samples in the same boot with no gap
(> ``GAP_FACTOR`` x interval) between them - gaps stay gaps, never interpolated.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from agentprof import clock
from agentprof.gates import RETRY_REASONS
from agentprof.sampler.procs import is_docker_vm

GAP_FACTOR = 2.0
MIB = 1024 * 1024


@dataclass
class Window:
    start_utc: str
    end_utc: str

    @property
    def seconds(self) -> float:
        return max(0.0, clock.parse_utc(self.end_utc) - clock.parse_utc(self.start_utc))


def pct(values: list[float], p: float) -> float | None:
    """Linear-interpolated percentile (p in 0..100); None for empty input."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def median(values: list[float]) -> float | None:
    return pct(values, 50)


# ---------------------------------------------------------------------------- jobs
def load_jobs(conn: sqlite3.Connection, w: Window) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM job WHERE COALESCE(requested_ts_utc, started_ts_utc) >= ? "
        "AND COALESCE(requested_ts_utc, started_ts_utc) < ? "
        "ORDER BY COALESCE(requested_ts_utc, started_ts_utc)",
        (w.start_utc, w.end_utc),
    ).fetchall()
    jobs = []
    for r in rows:
        j = dict(r)
        req, sta, fin = j["requested_mono_ns"], j["started_mono_ns"], j["finished_mono_ns"]
        j["queue_s"] = j["limiter_wait_s"]
        j["exec_s"] = (
            (fin - sta) / 1e9 if (fin is not None and sta is not None and fin >= sta) else None
        )
        j["turnaround_s"] = (
            (fin - req) / 1e9 if (fin is not None and req is not None and fin >= req) else None
        )
        ru_u, ru_s = j["rusage_children_user_s"], j["rusage_children_sys_s"]
        j["rusage_cpu_s"] = (
            (ru_u or 0) + (ru_s or 0) if (ru_u is not None or ru_s is not None) else None
        )
        jobs.append(j)
    return jobs


def attach_job_resources(conn: sqlite3.Connection, jobs: list[dict]) -> None:
    """Add attributed CPU, peak RSS sum (upper bound), sampled flag, coverage confidence."""
    if not jobs:
        return
    ids = [j["job_id"] for j in jobs]
    cpu: dict[str, float] = defaultdict(float)
    peak_rss: dict[str, int] = {}
    n_ident: dict[str, int] = defaultdict(int)
    for chunk in _chunks(ids, 500):
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT job_id, MAX(COALESCE(cpu_user_s,0)+COALESCE(cpu_system_s,0)) AS c "
            f"FROM process_sample WHERE job_id IN ({marks}) GROUP BY job_id, pid, ctime_mono_ns",
            chunk,
        ):
            cpu[r["job_id"]] += r["c"] or 0.0
            n_ident[r["job_id"]] += 1
        for r in conn.execute(
            f"SELECT job_id, MAX(s) AS peak FROM (SELECT job_id, ts_utc, SUM(rss_u64) AS s "
            f"FROM process_sample WHERE job_id IN ({marks}) GROUP BY job_id, ts_utc) "
            f"GROUP BY job_id",
            chunk,
        ):
            peak_rss[r["job_id"]] = r["peak"]
    for j in jobs:
        jid = j["job_id"]
        j["sampled"] = n_ident.get(jid, 0) > 0
        j["attributed_cpu_s"] = cpu.get(jid) if j["sampled"] else None
        j["peak_rss_sum"] = peak_rss.get(jid)
        ru = j.get("rusage_cpu_s")
        if j["sampled"] and ru and ru > 0:
            j["coverage"] = min(1.0, (cpu.get(jid) or 0.0) / ru)
        else:
            j["coverage"] = None


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def max_concurrency(intervals: list[tuple[float, float]]) -> int:
    events = []
    for s, e in intervals:
        if s is None or e is None or e < s:
            continue
        events.append((s, 1))
        events.append((e, -1))
    events.sort(key=lambda x: (x[0], x[1]))
    cur = best = 0
    for _, d in events:
        cur += d
        best = max(best, cur)
    return best


def job_interval(j: dict) -> tuple[float, float] | None:
    s = j.get("requested_ts_utc") or j.get("started_ts_utc")
    e = j.get("finished_ts_utc")
    if not s or not e:
        return None
    return clock.parse_utc(s), clock.parse_utc(e)


def waiting_distribution(jobs: list[dict]) -> dict[int, int]:
    """Histogram: at each job request, how many jobs (incl. itself) were waiting."""
    waits = []
    for j in jobs:
        if j.get("requested_ts_utc") and j.get("queue_s") is not None:
            s = clock.parse_utc(j["requested_ts_utc"])
            waits.append((s, s + j["queue_s"]))
    hist: dict[int, int] = defaultdict(int)
    for s, _ in waits:
        n = sum(1 for a, b in waits if a <= s < b or a == s)
        hist[n] += 1
    return dict(sorted(hist.items()))


# ---------------------------------------------------------------------------- host
@dataclass
class Bucket:
    start_utc: str
    n: int = 0
    cpu: list[float] = field(default_factory=list)
    pressure: list[float] = field(default_factory=list)
    pressure_sources: set = field(default_factory=set)
    avail: list[int] = field(default_factory=list)
    compressor: list[int] = field(default_factory=list)
    swap_used: list[int] = field(default_factory=list)
    os_level: list[int] = field(default_factory=list)
    pytest_runs: list[int] = field(default_factory=list)
    pytest_workers: list[int] = field(default_factory=list)
    os_warn_s: float = 0.0  # time at macOS pressure level >= 2 (warning)
    os_crit_s: float = 0.0  # time at level 4 (critical)
    swapin: int = 0
    swapout: int = 0
    compressions: int = 0
    disk_r: int = 0
    disk_w: int = 0
    disk_ms: int = 0
    dt: float = 0.0  # seconds covered by valid deltas
    have_swap_delta: bool = False
    have_disk_delta: bool = False


def _bucket_key(ts: str, bucket_s: int) -> str:
    epoch = clock.parse_utc(ts)
    return clock.utc_from_epoch(epoch - (epoch % bucket_s))


def host_buckets(
    conn: sqlite3.Connection, w: Window, bucket_s: int, interval_s: float
) -> list[Bucket]:
    rows = conn.execute(
        "SELECT * FROM host_sample WHERE ts_utc >= ? AND ts_utc < ? ORDER BY mono_ns, id",
        (w.start_utc, w.end_utc),
    ).fetchall()
    buckets: dict[str, Bucket] = {}
    prev = None
    for r in rows:
        key = _bucket_key(r["ts_utc"], bucket_s)
        b = buckets.setdefault(key, Bucket(start_utc=key))
        b.n += 1
        if r["cpu_percent"] is not None:
            b.cpu.append(r["cpu_percent"])
        if r["pressure_index"] is not None:
            b.pressure.append(r["pressure_index"])
            b.pressure_sources.add(r["pressure_source"])
        if r["mem_available_u64"] is not None:
            b.avail.append(r["mem_available_u64"])
        if r["compressor_bytes_u64"] is not None:
            b.compressor.append(r["compressor_bytes_u64"])
        if r["swap_used_u64"] is not None:
            b.swap_used.append(r["swap_used_u64"])
        for attr, col in (
            ("os_level", "os_pressure_level"),
            ("pytest_runs", "pytest_runs"),
            ("pytest_workers", "pytest_workers"),
        ):
            if r[col] is not None:
                getattr(b, attr).append(r[col])
        if prev is not None and prev["boot_id"] == r["boot_id"]:
            dt = (r["mono_ns"] - prev["mono_ns"]) / 1e9
            if 0 < dt <= GAP_FACTOR * interval_s:
                b.dt += dt
                lvl = prev["os_pressure_level"]
                if lvl is not None and lvl >= 2:
                    b.os_warn_s += dt
                if lvl is not None and lvl >= 4:
                    b.os_crit_s += dt
                d = _d(r, prev, "swapin_bytes_cum_u64")
                d2 = _d(r, prev, "swapout_bytes_cum_u64")
                if d is not None and d2 is not None:
                    b.swapin += d
                    b.swapout += d2
                    b.have_swap_delta = True
                c = _d(r, prev, "compress_cum_u64")
                if c is not None:
                    b.compressions += c
                dr, dw = (
                    _d(r, prev, "disk_read_bytes_cum_u64"),
                    _d(r, prev, "disk_write_bytes_cum_u64"),
                )
                if dr is not None and dw is not None:
                    b.disk_r += dr
                    b.disk_w += dw
                    b.have_disk_delta = True
                mr, mw = _d(r, prev, "disk_read_ms_cum_u64"), _d(r, prev, "disk_write_ms_cum_u64")
                if mr is not None and mw is not None:
                    b.disk_ms += mr + mw
        prev = r
    return [buckets[k] for k in sorted(buckets)]


def _d(cur, prev, key: str) -> int | None:
    a, b = cur[key], prev[key]
    if a is None or b is None or a < b:
        return None
    return a - b


def sample_coverage(conn: sqlite3.Connection, w: Window, interval_s: float) -> dict:
    rows = conn.execute(
        "SELECT mono_ns, boot_id, ts_utc FROM host_sample WHERE ts_utc >= ? AND ts_utc < ? "
        "ORDER BY mono_ns, id",
        (w.start_utc, w.end_utc),
    ).fetchall()
    covered = 0.0
    prev = None
    boots = set()
    for r in rows:
        boots.add(r["boot_id"])
        if prev is not None and prev["boot_id"] == r["boot_id"]:
            dt = (r["mono_ns"] - prev["mono_ns"]) / 1e9
            if 0 < dt <= GAP_FACTOR * interval_s:
                covered += dt
        prev = r
    gaps, clock_adj = [], []
    for r in conn.execute(
        "SELECT gaps_json FROM collection_coverage WHERE ts_utc >= ? AND ts_utc < ? "
        "AND gaps_json IS NOT NULL",
        (w.start_utc, w.end_utc),
    ):
        for g in json.loads(r["gaps_json"]):
            (gaps if g.get("kind") == "gap" else clock_adj).append(g)
    cov = conn.execute(
        "SELECT COUNT(*) AS n, SUM(docker_ok = 1) AS dok, SUM(docker_ok IS NOT NULL) AS dpolls, "
        "AVG(self_cpu_percent_since_start) AS self_cpu, MAX(self_rss_u64) AS self_rss "
        "FROM collection_coverage WHERE ts_utc >= ? AND ts_utc < ?",
        (w.start_utc, w.end_utc),
    ).fetchone()
    cycle_ms = [
        r[0]
        for r in conn.execute(
            "SELECT cycle_ms FROM collection_coverage WHERE ts_utc >= ? AND ts_utc < ? "
            "AND cycle_ms IS NOT NULL",
            (w.start_utc, w.end_utc),
        )
    ]
    return {
        "samples": len(rows),
        "covered_s": covered,
        "window_s": w.seconds,
        "pct_time_covered": (100.0 * covered / w.seconds) if w.seconds else None,
        "gaps": gaps,
        "clock_adjustments": clock_adj,
        "reboots": max(0, len(boots) - 1),
        "docker_polls": cov["dpolls"] or 0,
        "docker_ok": cov["dok"] or 0,
        "self_cpu_avg": cov["self_cpu"],
        "self_rss_max": cov["self_rss"],
        "cycle_ms_p50": pct(cycle_ms, 50),
        "cycle_ms_p99": pct(cycle_ms, 99),
    }


# ---------------------------------------------------------------------------- processes
def process_cpu_by_group(conn: sqlite3.Connection, w: Window) -> dict:
    """CPU-seconds observed in stored process samples, split into job-attributed vs not.

    Per identity (pid, ctime): max - min of cumulative CPU inside the window, so only CPU
    spent *between* sample boundaries is counted (a lower bound).
    """
    out = {"attributed_s": 0.0, "unattributed_s": 0.0}
    for r in conn.execute(
        "SELECT job_id IS NOT NULL AS attributed, "
        "MAX(COALESCE(cpu_user_s,0)+COALESCE(cpu_system_s,0)) - "
        "MIN(COALESCE(cpu_user_s,0)+COALESCE(cpu_system_s,0)) AS d "
        "FROM process_sample WHERE ts_utc >= ? AND ts_utc < ? "
        "GROUP BY pid, ctime_mono_ns, job_id IS NOT NULL",
        (w.start_utc, w.end_utc),
    ):
        out["attributed_s" if r["attributed"] else "unattributed_s"] += max(0.0, r["d"] or 0.0)
    return out


def top_consumers(conn: sqlite3.Connection, w: Window, limit: int = 10) -> list[dict]:
    """Processes outside any job, grouped by name: CPU-seconds and peak RSS sum."""
    cpu: dict[str, float] = defaultdict(float)
    idents: dict[str, int] = defaultdict(int)
    for r in conn.execute(
        "SELECT name, MAX(COALESCE(cpu_user_s,0)+COALESCE(cpu_system_s,0)) - "
        "MIN(COALESCE(cpu_user_s,0)+COALESCE(cpu_system_s,0)) AS d "
        "FROM process_sample WHERE job_id IS NULL AND ts_utc >= ? AND ts_utc < ? "
        "GROUP BY name, pid, ctime_mono_ns",
        (w.start_utc, w.end_utc),
    ):
        cpu[r["name"] or "?"] += max(0.0, r["d"] or 0.0)
        idents[r["name"] or "?"] += 1
    peak: dict[str, int] = {}
    peak_fp: dict[str, int | None] = {}
    for r in conn.execute(
        "SELECT name, MAX(s) AS peak, MAX(f) AS peak_fp FROM (SELECT name, ts_utc, "
        "SUM(rss_u64) AS s, SUM(phys_footprint_u64) AS f "
        "FROM process_sample WHERE job_id IS NULL AND ts_utc >= ? AND ts_utc < ? "
        "GROUP BY name, ts_utc) GROUP BY name",
        (w.start_utc, w.end_utc),
    ):
        peak[r["name"] or "?"] = r["peak"]
        peak_fp[r["name"] or "?"] = r["peak_fp"]
    names = set(cpu) | set(peak)
    rows = [
        {
            "name": n,
            "cpu_s": cpu.get(n, 0.0),
            "peak_rss_sum": peak.get(n),
            "peak_footprint_sum": peak_fp.get(n),
            "processes": idents.get(n, 0),
            "docker_vm": is_docker_vm(n),
        }
        for n in names
    ]
    by_cpu = sorted(rows, key=lambda r: -r["cpu_s"])[:limit]
    by_rss = sorted(rows, key=lambda r: -(r["peak_rss_sum"] or 0))[:limit]
    seen, merged = set(), []
    for r in by_cpu + by_rss:
        if r["name"] not in seen:
            seen.add(r["name"])
            merged.append(r)
    return merged


def docker_vm_footprint(conn: sqlite3.Connection, w: Window) -> dict | None:
    rows = conn.execute(
        "SELECT name, ts_utc, rss_u64, pid, ctime_mono_ns, "
        "COALESCE(cpu_user_s,0)+COALESCE(cpu_system_s,0) AS c "
        "FROM process_sample WHERE ts_utc >= ? AND ts_utc < ?",
        (w.start_utc, w.end_utc),
    ).fetchall()
    vm = [r for r in rows if is_docker_vm(r["name"])]
    if not vm:
        return None
    per_ts: dict[str, int] = defaultdict(int)
    cum: dict[tuple, list[float]] = defaultdict(list)
    for r in vm:
        per_ts[r["ts_utc"]] += r["rss_u64"] or 0
        cum[(r["pid"], r["ctime_mono_ns"])].append(r["c"])
    rss = list(per_ts.values())
    return {
        "processes": sorted({r["name"] for r in vm}),
        "rss_sum_avg": sum(rss) / len(rss),
        "rss_sum_peak": max(rss),
        "cpu_s": sum(max(v) - min(v) for v in cum.values()),
    }


def container_summary(conn: sqlite3.Connection, w: Window) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT COALESCE(container_name, container_id) AS name, MAX(image) AS image, "
            "AVG(cpu_percent) AS cpu_avg, MAX(cpu_percent) AS cpu_peak, "
            "AVG(mem_usage_u64) AS mem_avg, MAX(mem_usage_u64) AS mem_peak, COUNT(*) AS samples "
            "FROM container_sample WHERE ts_utc >= ? AND ts_utc < ? "
            "GROUP BY COALESCE(container_name, container_id) ORDER BY mem_peak DESC",
            (w.start_utc, w.end_utc),
        )
    ]


def jobs_active_per_bucket(jobs: list[dict], bucket_s: int) -> dict[str, dict[str, int]]:
    """bucket_start_utc -> {category: number of jobs active at any point in the bucket}."""
    out: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for j in jobs:
        iv = job_interval(j)
        if iv is None:
            continue
        s, e = iv
        t = s - (s % bucket_s)
        while t <= e:
            out[clock.utc_from_epoch(t)][j["category"]] += 1
            t += bucket_s
    return out


def collector_anomalies(conn: sqlite3.Connection, w: Window) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT level, component, message, COUNT(*) AS n, MIN(ts_utc) AS first, "
            "MAX(ts_utc) AS last FROM collector_log WHERE ts_utc >= ? AND ts_utc < ? "
            "AND level IN ('warn','error') GROUP BY level, component, message ORDER BY n DESC",
            (w.start_utc, w.end_utc),
        )
    ]


# ---------------------------------------------------------------------------- limiter rejections
def load_gate_events(conn: sqlite3.Connection, w: Window, lookback_s: float = 0.0) -> list[dict]:
    start = (
        clock.utc_from_epoch(clock.parse_utc(w.start_utc) - lookback_s)
        if lookback_s
        else w.start_utc
    )
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM gate_event WHERE decision = 'rejected' AND ts_utc >= ? AND ts_utc < ? "
            "ORDER BY ts_utc, id",
            (start, w.end_utc),
        )
    ]


def attach_rejection_backoff(jobs: list[dict], gates: list[dict], window_s: float) -> dict:
    """Attribute retry-type (concurrency, memory_pressure) rejections to the job that later ran in the same session.

    A rejection belongs to the first job requested by the same Claude session in the same
    category after it (within ``window_s``) and after that session's previous job request.
    The job's ``backoff_s`` is the monotonic time from its first such rejection to its
    request; ``queue_s`` becomes limiter wait + back-off. Rejections with no later job are
    counted as ``abandoned``. Per job; never summed across overlapping jobs.
    """
    for j in jobs:
        j.setdefault("rejections", 0)
        j.setdefault("backoff_s", None)
    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for j in jobs:
        if j.get("claude_session_hash") and j.get("requested_mono_ns") is not None:
            by_key[(j["claude_session_hash"], j["category"])].append(j)
    for js in by_key.values():
        js.sort(key=lambda j: j["requested_mono_ns"])
    matched: set[int] = set()
    for g in gates:
        if g["reason"] not in RETRY_REASONS or not g.get("claude_session_hash"):
            continue
        prev_req = None
        for j in by_key.get((g["claude_session_hash"], g["category"]), []):
            req = j["requested_mono_ns"]
            if req <= g["mono_ns"]:
                prev_req = req
                continue
            # Same boot sanity check: monotonic and wall deltas must roughly agree.
            mono_gap = (req - g["mono_ns"]) / 1e9
            wall_gap = clock.parse_utc(j["requested_ts_utc"]) - clock.parse_utc(g["ts_utc"])
            if (
                mono_gap <= window_s
                and abs(mono_gap - wall_gap) < 60
                and (prev_req is None or prev_req < g["mono_ns"])
            ):
                j["rejections"] += 1
                j["backoff_s"] = max(j["backoff_s"] or 0.0, mono_gap)
                matched.add(g["id"])
            break
    for j in jobs:
        if j["backoff_s"] is not None:
            j["queue_s"] = (j.get("limiter_wait_s") or 0.0) + j["backoff_s"]
    by_reason: dict[str, int] = defaultdict(int)
    for g in gates:
        by_reason[g["reason"]] += 1
    conc = [g for g in gates if g["reason"] in RETRY_REASONS]
    return {
        "total": len(gates),
        "by_reason": dict(sorted(by_reason.items())),
        "sessions": len({g["claude_session_hash"] for g in gates if g.get("claude_session_hash")}),
        "concurrency": len(conc),
        "matched": len(matched),
        "abandoned": len(conc) - len(matched),
        "delayed_jobs": [j for j in jobs if j["backoff_s"] is not None],
    }


# ---------------------------------------------------------------------------- restarts
def restart_forensics(
    conn: sqlite3.Connection, w: Window, minutes: int = 15, interval_s: float = 5.0
) -> list[dict]:
    """For every boot change in the window: the final ``minutes`` of the previous boot.

    On this machine freezes end in a forced restart, so the minutes before a boot change are
    the freeze run-up. ``silent_before_boot_s`` (next boot time - last sample) estimates how
    long the collector itself was starved before the restart (an upper bound: it includes
    shutdown and boot time).
    """
    rows = conn.execute(
        "SELECT * FROM host_sample WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc, id",
        (clock.utc_from_epoch(clock.parse_utc(w.start_utc) - 86400), w.end_utc),
    ).fetchall()
    out = []
    for i in range(1, len(rows)):
        prev_boot, new = rows[i - 1], rows[i]
        if new["boot_id"] == prev_boot["boot_id"] or new["ts_utc"] < w.start_utc:
            continue
        last_epoch = clock.parse_utc(prev_boot["ts_utc"])
        tail = [
            r
            for r in rows[:i]
            if r["boot_id"] == prev_boot["boot_id"]
            and clock.parse_utc(r["ts_utc"]) >= last_epoch - minutes * 60
        ]
        per_min: dict[str, dict] = {}
        prev = None
        for r in tail:
            key = r["ts_utc"][:16]
            m = per_min.setdefault(
                key,
                {
                    "minute": key,
                    "level": [],
                    "avail": [],
                    "compressor": [],
                    "swap_used": [],
                    "swap_io": 0,
                    "swap_io_known": False,
                    "runs": [],
                    "workers": [],
                    "cpu": [],
                },
            )
            for k, col in (
                ("level", "os_pressure_level"),
                ("avail", "mem_available_u64"),
                ("compressor", "compressor_bytes_u64"),
                ("swap_used", "swap_used_u64"),
                ("runs", "pytest_runs"),
                ("workers", "pytest_workers"),
                ("cpu", "cpu_percent"),
            ):
                if r[col] is not None:
                    m[k].append(r[col])
            if (
                prev is not None
                and 0 < (r["mono_ns"] - prev["mono_ns"]) / 1e9 <= GAP_FACTOR * interval_s
            ):
                a, b = _d(r, prev, "swapin_bytes_cum_u64"), _d(r, prev, "swapout_bytes_cum_u64")
                if a is not None and b is not None:
                    m["swap_io"] += a + b
                    m["swap_io_known"] = True
            prev = r
        stalls = []
        for c in conn.execute(
            "SELECT gaps_json FROM collection_coverage WHERE ts_utc >= ? AND ts_utc <= ? AND gaps_json IS NOT NULL",
            (tail[0]["ts_utc"] if tail else prev_boot["ts_utc"], prev_boot["ts_utc"]),
        ):
            stalls += [g for g in json.loads(c["gaps_json"]) if g.get("cause") == "missed_cycles"]
        top = [
            dict(t)
            for t in conn.execute(
                "SELECT name, COUNT(*) AS n, SUM(rss_u64) AS rss, SUM(phys_footprint_u64) AS fp FROM process_sample "
                "WHERE boot_id = ? AND ts_utc = (SELECT MAX(ts_utc) FROM process_sample WHERE boot_id = ? AND ts_utc <= ?) "
                "GROUP BY name ORDER BY rss DESC LIMIT 8",
                (prev_boot["boot_id"], prev_boot["boot_id"], prev_boot["ts_utc"]),
            )
        ]
        out.append(
            {
                "last_sample_utc": prev_boot["ts_utc"],
                "next_boot_utc": clock.utc_from_epoch(new["boot_id"]),
                "silent_before_boot_s": max(0.0, new["boot_id"] - last_epoch),
                "minutes": [per_min[k] for k in sorted(per_min)],
                "stalls": stalls,
                "top": top,
            }
        )
    return out
