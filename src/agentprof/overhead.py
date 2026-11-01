"""``agentprof doctor --overhead``: measure collector and wrapper cost (spec §I.12, §J.0).

Runs the real collector in a *separate* process against the real process table, using a
temporary AGENTPROF_HOME (the real database is never touched), while this process acts as
an independent observer. Then times wrapped vs. bare ``/usr/bin/true`` runs.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

from agentprof.analysis.correlate import pct

BUDGET = {
    "collector_cpu_percent": 1.5,  # of one core, average
    "collector_rss_mb": 200.0,
    "cycle_ms_p99": 50.0,
    "wrapper_added_ms_median": 10.0,
    "db_growth_mb_per_day": 100.0,
}


def _agentprof_cmd() -> list[str]:
    exe = Path(sys.executable).parent / "agentprof"
    if exe.exists():
        return [str(exe)]
    found = shutil.which("agentprof")
    return [found] if found else [sys.executable, "-m", "agentprof"]


def measure_wrapper(runs: int = 200, env: dict | None = None) -> dict:
    true = shutil.which("true") or "/usr/bin/true"
    base = _agentprof_cmd()
    control, wrapped = [], []
    for _ in range(runs):
        t = time.perf_counter()
        subprocess.run([true], env=env, check=False)
        control.append((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        subprocess.run([*base, "run", "--", true], env=env, check=False)
        wrapped.append((time.perf_counter() - t) * 1000)
    c, w = pct(control, 50), pct(wrapped, 50)
    return {
        "runs": runs,
        "control_median_ms": round(c, 2),
        "wrapped_median_ms": round(w, 2),
        "added_median_ms": round(w - c, 2),
        "wrapped_p90_ms": round(pct(wrapped, 90), 2),
        "command": " ".join(base),
    }


def run(seconds: float = 60.0, wrapper_runs: int = 200, progress=print) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="agentprof-overhead-"))
    env = {**os.environ, "AGENTPROF_HOME": str(tmp)}
    env.pop("AGENTPROF_JOB_ID", None)
    try:
        # Baseline: size of an empty, migrated database.
        subprocess.run(
            [sys.executable, "-m", "agentprof", "collect", "--max-cycles", "0"],
            env=env,
            check=False,
            capture_output=True,
        )
        base_size = _db_size(tmp)
        progress(f"running collector for {seconds:.0f} s against the real process table …")
        child = subprocess.Popen(
            [sys.executable, "-m", "agentprof", "collect", "--duration", str(seconds)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        obs = psutil.Process(child.pid)
        cpu_samples, rss = [], []
        obs.cpu_percent(None)
        t0 = time.monotonic()
        while child.poll() is None:
            time.sleep(1.0)
            try:
                with obs.oneshot():
                    cpu_samples.append(obs.cpu_percent(None))
                    rss.append(obs.memory_info().rss)
            except psutil.Error:
                break
        elapsed = time.monotonic() - t0
        err = child.stderr.read().decode(errors="replace") if child.stderr else ""
        db = tmp / "agentprof.db"
        cycle_ms, proc_ms, self_cpu, self_rss, n_cycles = [], [], None, None, 0
        if db.exists():
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            rows = con.execute(
                "SELECT cycle_ms, self_cpu_percent_since_start, self_rss_u64, proc_ms "
                "FROM collection_coverage"
            ).fetchall()
            con.close()
            n_cycles = len(rows)
            cycle_ms = [r[0] for r in rows if r[0] is not None]
            proc_ms = [r[3] for r in rows if r[3] is not None]
            if rows:
                self_cpu, self_rss = rows[-1][1], max((r[2] or 0) for r in rows)
        per_day_mb = _steady_growth_per_day_mb(db, base_size, elapsed, n_cycles)
        progress(f"timing wrapper overhead over {wrapper_runs} runs …")
        wrapper = measure_wrapper(wrapper_runs, env)
        # Exclude the observer warm-up sample (first interval includes interpreter start).
        steady = cpu_samples[2:] or cpu_samples
        result = {
            "duration_s": round(elapsed, 1),
            "cycles": n_cycles,
            "observer_cpu_percent_avg": round(sum(steady) / len(steady), 3) if steady else None,
            "observer_rss_mb_max": round(max(rss) / 1024**2, 1) if rss else None,
            "self_cpu_percent_since_start": self_cpu,
            "self_rss_mb_max": round(self_rss / 1024**2, 1) if self_rss else None,
            "cycle_ms_p50": pct(cycle_ms, 50),
            "cycle_ms_p99": pct(cycle_ms, 99),
            "cycle_ms_max": max(cycle_ms) if cycle_ms else None,
            "proc_walk_ms_p50": pct(proc_ms, 50),
            "proc_walk_ms_p99": pct(proc_ms, 99),
            "db_growth_mb_per_hour": round(per_day_mb / 24, 2),
            "db_growth_mb_per_day": round(per_day_mb, 1),
            "wrapper": wrapper,
            "collector_stderr": err[-500:] if err else "",
        }
        result["verdict"] = verdict(result)
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _steady_growth_per_day_mb(db: Path, base_size: int, elapsed: float, n_cycles: int) -> float:
    """Extrapolate DB growth from steady-state cycles.

    The first cycle stores every resident process (first sighting) and the WAL file holds
    uncheckpointed pages, so a raw size delta over a short run overstates growth. Compact
    the (temporary) database, then scale its data size by the share of process rows that
    were written after the first cycle.
    """
    if not db.exists() or n_cycles < 2:
        return 0.0
    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("VACUUM")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        first_ts = con.execute("SELECT MIN(ts_utc) FROM collection_coverage").fetchone()[0]
        total = con.execute("SELECT COUNT(*) FROM process_sample").fetchone()[0] or 0
        first = (
            con.execute(
                "SELECT COUNT(*) FROM process_sample WHERE ts_utc = ?", (first_ts,)
            ).fetchone()[0]
            or 0
        )
    finally:
        con.close()
    data = max(0, _db_size(db.parent) - base_size)
    steady_share = (total - first) / total if total else 1.0
    per_cycle = data * steady_share / (n_cycles - 1)
    cycles_per_day = 86400 / (elapsed / n_cycles)
    return per_cycle * cycles_per_day / 1024**2


def _db_size(home: Path) -> int:
    return sum(p.stat().st_size for p in home.glob("agentprof.db*") if p.is_file())


def verdict(r: dict) -> dict:
    def chk(value, limit):
        if value is None:
            return "not measured"
        return "PASS" if value < limit else "OVER BUDGET"

    return {
        "collector_cpu": chk(r["observer_cpu_percent_avg"], BUDGET["collector_cpu_percent"]),
        "collector_rss": chk(r["observer_rss_mb_max"], BUDGET["collector_rss_mb"]),
        "cycle_p99": chk(r.get("proc_walk_ms_p99"), BUDGET["cycle_ms_p99"]),
        "wrapper_latency": chk(r["wrapper"]["added_median_ms"], BUDGET["wrapper_added_ms_median"]),
        "db_growth": chk(r["db_growth_mb_per_day"], BUDGET["db_growth_mb_per_day"]),
    }


def render(r: dict) -> str:
    v = r["verdict"]
    w = r["wrapper"]
    lines = [
        f"agentprof overhead measurement ({r['duration_s']} s, {r['cycles']} cycles)",
        "",
        f"  collector CPU (observer, avg): {r['observer_cpu_percent_avg']}% of one core   budget < {BUDGET['collector_cpu_percent']}%   {v['collector_cpu']}",
        f"  collector CPU (self, since start): {r['self_cpu_percent_since_start']}%",
        f"  collector RSS (observer, max): {r['observer_rss_mb_max']} MB   budget < {BUDGET['collector_rss_mb']:.0f} MB   {v['collector_rss']}",
        f"  process walk p50 / p99: {r.get('proc_walk_ms_p50')} / {r.get('proc_walk_ms_p99')} ms   budget p99 < {BUDGET['cycle_ms_p99']:.0f} ms   {v['cycle_p99']}",
        f"  whole cycle (incl. ingest, host, Docker poll) p50 / p99 / max: {r['cycle_ms_p50']} / {r['cycle_ms_p99']} / {r['cycle_ms_max']} ms",
        f"  DB growth: {r['db_growth_mb_per_hour']} MB/h ≈ {r['db_growth_mb_per_day']} MB/day (extrapolated)   budget < {BUDGET['db_growth_mb_per_day']:.0f} MB/day   {v['db_growth']}",
        f"  wrapper added latency (median of {w['runs']}): {w['added_median_ms']} ms "
        f"(control {w['control_median_ms']} ms, wrapped {w['wrapped_median_ms']} ms)   budget < {BUDGET['wrapper_added_ms_median']:.0f} ms   {v['wrapper_latency']}",
        "",
        "  These are Phase 1 targets, not guarantees. If the cycle cost is over budget, raise",
        "  [collect] proc_interval_s to 10. Wrapper latency is dominated by Python interpreter startup.",
    ]
    if r.get("collector_stderr"):
        lines += [
            "",
            "  collector stderr (tail):",
            "  " + r["collector_stderr"].replace("\n", "\n  "),
        ]
    return "\n".join(lines) + "\n"
