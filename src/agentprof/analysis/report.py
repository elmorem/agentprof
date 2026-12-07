"""Daily and weekly Markdown reports (spec §G) with honesty labels enforced by lint (§G.4).

Reports are static Markdown, written to ``reports/`` and printed to stdout. Analysis is
read-only against the database.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from agentprof import clock
from agentprof.analysis import correlate as cx
from agentprof.analysis import incidents as ix
from agentprof.analysis import offload
from agentprof.analysis.pressure import LABEL as PRESSURE_LABEL
from agentprof.config import Config

# ---------------------------------------------------------------------------- labels (§G.4)
L_AVAILABLE = "available memory (estimate)"
L_PRESSURE = PRESSURE_LABEL
L_RSS = "RSS sum (upper bound)"
L_DOCKER = "never summed"
L_CANDIDATE = offload.LABEL
L_SWAP_OCC = "swap occupancy"
L_SWAP_ACT = "swap activity"
L_OBSERVATIONAL = "observational"
L_INFERENCE = "inference"
L_UNSUPPORTED = "unsupported"
L_SAMPLE_BOUNDARY = (
    "process-level resource data exists only for processes alive at a sample boundary"
)
L_QUEUE_OVERLAP = "NOT user wall-clock saved"
L_BACKOFF = "rejection back-off"
L_OS_PRESSURE = "macOS pressure level"
LEVEL_NAMES = {1: "normal", 2: "warning", 4: "critical"}


def lvl(values: list[int]) -> str:
    if not values:
        return "—"
    v = max(values)
    return LEVEL_NAMES.get(v, str(v))


L_HEURISTIC_VM = "Docker VM (heuristic)"

LINT_RULES: dict[str, tuple[str, ...]] = {
    "memory": (L_AVAILABLE,),
    "pressure": (L_PRESSURE,),
    "rss_sum": (L_RSS,),
    "docker": (L_DOCKER,),
    "offload": (L_CANDIDATE,),
    "swap": (L_SWAP_OCC, L_SWAP_ACT),
    "disk": (L_INFERENCE,),
    "correlation": (L_OBSERVATIONAL,),
    "processes": (L_SAMPLE_BOUNDARY,),
    "queue": (L_QUEUE_OVERLAP,),
    "rejections": (L_BACKOFF, L_OBSERVATIONAL),
    "restarts": (L_OBSERVATIONAL, "upper bound"),
    "incidents": (L_OBSERVATIONAL, L_AVAILABLE, L_SWAP_ACT),
    "metric_matrix": (L_UNSUPPORTED,),
}

# Words that imply causation; allowed only inside the experiment-plan section.
CAUSAL_WORDS = ("caused by", "causes ", "proves", "proven speedup", "will speed up")


def lint(markdown: str, present: set[str]) -> list[str]:
    """Return a list of violations (empty = compliant)."""
    problems = []
    low = markdown.lower()
    for flag in sorted(present):
        for label in LINT_RULES.get(flag, ()):
            if label.lower() not in low:
                problems.append(f"missing label for {flag!r}: {label!r}")
    head = low.split("## proposed next experiment", 1)[0]
    for word in CAUSAL_WORDS:
        if word in head:
            problems.append(f"causal language outside experiment section: {word.strip()!r}")
    return problems


# ---------------------------------------------------------------------------- formatting
DASH = "—"


def fb(n: float | None) -> str:
    """Bytes -> GiB/MiB string; None -> dash (absent, never zero)."""
    if n is None:
        return DASH
    if abs(n) >= 1024**3:
        return f"{n / 1024**3:.2f} GiB"
    return f"{n / 1024**2:.0f} MiB"


def fs(s: float | None) -> str:
    if s is None:
        return DASH
    if s < 1:
        return f"{s * 1000:.0f} ms"
    if s < 120:
        return f"{s:.1f} s"
    if s < 7200:
        return f"{s / 60:.1f} min"
    return f"{s / 3600:.1f} h"


def fp(x: float | None, digits: int = 1) -> str:
    return DASH if x is None else f"{x:.{digits}f}%"


def fn(x: float | None, digits: int = 1) -> str:
    return DASH if x is None else f"{x:.{digits}f}"


def table(headers: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |")
    return "\n".join(out)


def _avg(v: list[float]) -> float | None:
    return sum(v) / len(v) if v else None


# ---------------------------------------------------------------------------- report
@dataclass
class Report:
    kind: str
    window: cx.Window
    markdown: str
    present: set[str] = field(default_factory=set)
    lint_problems: list[str] = field(default_factory=list)


def _window(kind: str, since: str | None, now: datetime | None) -> cx.Window:
    now = now or datetime.now(UTC)
    if since:
        start = datetime.fromisoformat(since.replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
    else:
        start = now - (timedelta(days=7) if kind == "weekly" else timedelta(days=1))
    return cx.Window(
        start_utc=clock.format_utc(int(start.timestamp() * 1e9)),
        end_utc=clock.format_utc(int(now.timestamp() * 1e9)),
    )


def build(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    kind: str = "daily",
    since: str | None = None,
    now: datetime | None = None,
) -> Report:
    w = _window(kind, since, now)
    interval = cfg.collect.host_interval_s
    bucket_s = 3600
    present: set[str] = {"metric_matrix", "correlation", "disk", "processes"}
    meta = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM meta")}
    ncpu = int(meta.get("logical_cpus") or os.cpu_count() or 1)

    jobs = cx.load_jobs(conn, w)
    cx.attach_job_resources(conn, jobs)
    window_s = cfg.limiter.backoff_window_min * 60
    gates = cx.load_gate_events(conn, w, lookback_s=window_s)
    rej = cx.attach_rejection_backoff(jobs, gates, window_s)
    gates_in_window = [g for g in gates if g["ts_utc"] >= w.start_utc]
    rej_per_hour: dict[str, int] = defaultdict(int)
    for g in gates_in_window:
        rej_per_hour[cx._bucket_key(g["ts_utc"], bucket_s)] += 1
    buckets = cx.host_buckets(conn, w, bucket_s, interval)
    cov = cx.sample_coverage(conn, w, interval)
    pcpu = cx.process_cpu_by_group(conn, w)
    top = cx.top_consumers(conn, w)
    vm = cx.docker_vm_footprint(conn, w)
    containers = cx.container_summary(conn, w)
    anomalies = cx.collector_anomalies(conn, w)
    active = cx.jobs_active_per_bucket(jobs, bucket_s)

    if buckets:
        present |= {"memory", "pressure", "swap"}
    if jobs:
        present.add("queue")
    if top or any(j.get("peak_rss_sum") for j in jobs) or vm:
        present.add("rss_sum")
    if containers or vm:
        present.add("docker")

    title = "Daily" if kind == "daily" else "Weekly"
    md: list[str] = [
        f"# agentprof {title.lower()} report",
        "",
        f"- Window (UTC): `{w.start_utc}` → `{w.end_utc}`",
        f"- Host: `{meta.get('host_id', 'local')}` · model `{meta.get('machine_model', 'unknown')}` · {ncpu} logical CPUs",
        f"- Generated: `{clock.utc_now()}` · all data local; nothing leaves this machine.",
        "",
    ]

    # 1. Coverage ------------------------------------------------------------------
    host_used_core_s = sum((_avg(b.cpu) or 0) / 100.0 * ncpu * b.dt for b in buckets if b.cpu)
    stored_s = pcpu["attributed_s"] + pcpu["unattributed_s"]
    unattributed_s = max(0.0, host_used_core_s - stored_s)

    def share(x: float) -> str:
        return fp(100.0 * x / host_used_core_s) if host_used_core_s > 0 else DASH

    sleep_gaps = [g for g in cov["gaps"] if g.get("cause") == "sleep"]
    md += [
        "## 1. Coverage",
        "",
        f"- Time with valid samples: **{fp(cov['pct_time_covered'])}** of the window "
        f"({cov['samples']} host samples; {len(cov['gaps'])} gaps, {len(sleep_gaps)} of them sleep/wake; "
        f"{cov['reboots']} reboot(s)). Gaps are shown as gaps, never interpolated.",
        f"- Docker probe availability: {cov['docker_ok']}/{cov['docker_polls']} polls succeeded "
        "(Docker stopped or idle is a normal state, not an error).",
        f"- CPU accounting (core-seconds, share of host CPU used): job-attributed processes {share(pcpu['attributed_s'])}; "
        f"other sampled processes {share(pcpu['unattributed_s'])}; "
        f"**unattributed** (host CPU not seen in any stored process sample) {share(unattributed_s)}.",
        f"- Collector self-cost: avg CPU {fp(cov['self_cpu_avg'], 2)} of one core, "
        f"max RSS {fb(cov['self_rss_max'])}, cycle p50 {fn(cov['cycle_ms_p50'], 0)} ms / "
        f"p99 {fn(cov['cycle_ms_p99'], 0)} ms.",
        f"- Note: {L_SAMPLE_BOUNDARY}. Processes that start and exit between samples "
        "(compiler invocations, `git`, `docker exec`) leave no process rows; their CPU is still "
        "captured exactly in each job's rusage totals.",
        "",
    ]

    # 2. Pressure timeline -----------------------------------------------------------
    md += [
        "## 2. Pressure timeline (hourly buckets, UTC)",
        "",
        f"`{L_PRESSURE}` is a heuristic built from {L_AVAILABLE}, compressor occupancy, "
        f"compression rate and {L_SWAP_ACT}. The {L_OS_PRESSURE} (normal / warning / critical, from "
        "`kern.memorystatus_vm_pressure_level`) is the operating system's own judgement and is shown beside it. "
        f"{L_SWAP_ACT.capitalize()} (swap-in/out deltas) is what indicates current memory pain; "
        f"{L_SWAP_OCC} only shows what was swapped at some point since boot. "
        f"Relationships between jobs and pressure are {L_OBSERVATIONAL}, not causal. "
        f"Disk rates are host-level counters; attributing them to processes is {L_INFERENCE} "
        "(per-process disk I/O is unsupported on macOS).",
        "",
    ]
    if buckets:
        rows = []
        for b in buckets:
            dt = b.dt or None
            cats = active.get(b.start_utc, {})
            rows.append(
                [
                    b.start_utc[5:16].replace("T", " "),
                    f"{fn(_avg(b.cpu), 0)} / {fn(max(b.cpu) if b.cpu else None, 0)}",
                    f"{fn(_avg(b.pressure), 0)} / {fn(max(b.pressure) if b.pressure else None, 0)}"
                    + (" ⚠︎degraded" if "heuristic-available-only" in b.pressure_sources else ""),
                    fb(min(b.avail) if b.avail else None),
                    fb(max(b.compressor) if b.compressor else None),
                    f"{fb(b.swapin)} / {fb(b.swapout)}" if b.have_swap_delta else DASH,
                    fb(max(b.swap_used) if b.swap_used else None),
                    (
                        f"{b.disk_r / dt / 1e6:.1f} / {b.disk_w / dt / 1e6:.1f}"
                        if (b.have_disk_delta and dt)
                        else DASH
                    ),
                    ", ".join(f"{c}×{n}" for c, n in sorted(cats.items())) or DASH,
                    rej_per_hour.get(b.start_utc, 0),
                    lvl(b.os_level),
                    f"{max(b.pytest_runs) if b.pytest_runs else DASH} / {max(b.pytest_workers) if b.pytest_workers else DASH}",
                ]
            )
        md.append(
            table(
                [
                    "Hour",
                    "CPU avg/max %",
                    f"{L_PRESSURE} avg/max",
                    f"min {L_AVAILABLE}",
                    "max compressor",
                    f"{L_SWAP_ACT} in/out",
                    f"max {L_SWAP_OCC}",
                    "disk R/W MB/s",
                    "jobs active",
                    "limiter rejections",
                    f"max {L_OS_PRESSURE}",
                    "max pytest runs / workers",
                ],
                rows,
            )
        )
        warn_s = sum(b.os_warn_s for b in buckets)
        crit_s = sum(b.os_crit_s for b in buckets)
        if any(b.os_level for b in buckets):
            md += [
                "",
                f"Time at {L_OS_PRESSURE} warning or worse: **{fs(warn_s)}**; critical: **{fs(crit_s)}** "
                f"(of {fs(cov['covered_s'])} sampled).",
            ]
    else:
        md.append("_No host samples in this window._")
    md.append("")

    # 3. Jobs ------------------------------------------------------------------------
    md += _jobs_section(jobs, cfg)
    if gates_in_window:
        present.add("rejections")
    md += _rejections_section(rej, gates_in_window, cfg)

    # 4. Top consumers ------------------------------------------------------------------
    md += ["## 4. Top consumers outside any job", ""]
    if top:
        md.append(
            table(
                [
                    "Process name",
                    "CPU (core-s)",
                    f"peak {L_RSS}",
                    "peak footprint sum",
                    "processes",
                    L_HEURISTIC_VM,
                ],
                [
                    [
                        t["name"],
                        fn(t["cpu_s"]),
                        fb(t["peak_rss_sum"]),
                        fb(t.get("peak_footprint_sum")),
                        t["processes"],
                        "yes" if t["docker_vm"] else "",
                    ]
                    for t in top
                ],
            )
        )
        md.append("")
        md.append(
            f"RSS includes shared pages, so any sum across processes is an upper bound — shown as {L_RSS}. "
            "Footprint is macOS `phys_footprint` (Activity Monitor's \"Memory\"), closer to each process's "
            "own cost; process names that are bare version numbers (e.g. `2.1.309`) are typically Claude Code."
        )
    else:
        md.append("_No process samples outside jobs in this window._")
    md.append("")

    # 5. Docker -----------------------------------------------------------------------
    md += [
        "## 5. Docker",
        "",
        "Containers run inside the Docker VM, so container numbers and the VM's host-process "
        f"numbers overlap. They are reported side by side and are {L_DOCKER}.",
        "",
    ]
    if vm:
        md.append(
            table(
                [
                    L_HEURISTIC_VM + " host footprint",
                    f"avg {L_RSS}",
                    f"peak {L_RSS}",
                    "CPU (core-s)",
                ],
                [
                    [
                        ", ".join(vm["processes"]),
                        fb(vm["rss_sum_avg"]),
                        fb(vm["rss_sum_peak"]),
                        fn(vm["cpu_s"]),
                    ]
                ],
            )
        )
        md.append("")
    if containers:
        md.append(
            table(
                ["Container", "Image", "CPU avg %", "CPU peak %", "Mem avg", "Mem peak", "Samples"],
                [
                    [
                        c["name"],
                        c["image"] or DASH,
                        fn(c["cpu_avg"]),
                        fn(c["cpu_peak"]),
                        fb(c["mem_avg"]),
                        fb(c["mem_peak"]),
                        c["samples"],
                    ]
                    for c in containers
                ],
            )
        )
    elif not vm:
        md.append("_No Docker data in this window (Docker absent, stopped, or disabled)._")
    md.append("")

    # 6. Anomalies ----------------------------------------------------------------------
    md += ["## 6. Anomalies", ""]
    items = []
    for g in cov["gaps"][:20]:
        items.append(
            f"- Gap ({g.get('cause')}): {fs(g.get('gap_s'))} from `{g.get('from_utc')}` to `{g.get('to_utc')}`"
        )
    for c in cov["clock_adjustments"][:20]:
        items.append(f"- clock_adjustment: {c.get('drift_s')} s at `{c.get('to_utc')}`")
    if cov["reboots"]:
        items.append(
            f"- {cov['reboots']} reboot(s): samples are never joined across boot boundaries."
        )
    for a in anomalies[:20]:
        items.append(
            f"- collector {a['level']} [{a['component']}] {a['message']} ×{a['n']} (last `{a['last']}`)"
        )
    if unattributed_s > 0 and host_used_core_s > 0 and unattributed_s / host_used_core_s > 0.3:
        items.append(
            f"- High unattributed CPU share ({share(unattributed_s)}): short-lived or below-threshold processes dominate."
        )
    md += items or ["_None._"]
    md.append("")

    # 6b. Before each restart ---------------------------------------------------------
    restarts = cx.restart_forensics(conn, w, interval_s=interval)
    if restarts:
        present.add("restarts")
        md += _restarts_section(restarts)

    # 6c. Pressure incidents & runaway processes ------------------------------------
    incs = ix.load(conn, cfg, w.start_utc, w.end_utc)
    runaways = ix.load_runaways(conn, w.start_utc, w.end_utc)
    if incs or runaways:
        present.add("incidents")
        md += _incidents_section(incs, runaways, cfg)

    # Metric availability --------------------------------------------------------------
    md += [
        "## Metric availability on this host",
        "",
        table(
            ["Metric", "Status"],
            [
                ["Per-process disk I/O", f"{L_UNSUPPORTED} on macOS — absent, not zero"],
                [
                    "Disk busy time / utilization %",
                    f"{L_UNSUPPORTED} on macOS — host read/write time deltas only (estimate)",
                ],
                ["CPU pressure stall (PSI)", f"{L_UNSUPPORTED} on macOS (Linux-only)"],
                [
                    "Memory pressure level",
                    f"{L_OS_PRESSURE} recorded (`kern.memorystatus_vm_pressure_level`); `{L_PRESSURE}` adds a graded estimate",
                ],
                [
                    "Available memory",
                    f"{L_AVAILABLE}: macOS reports inactive + free (conservative)",
                ],
                ["Involuntary context switches", f"{L_UNSUPPORTED} on macOS (always 0)"],
            ],
        ),
        "",
    ]

    if kind == "weekly":
        present.add("offload")
        md += _weekly_sections(jobs, buckets, cov, top, containers, w, cfg)

    text = "\n".join(md).rstrip() + "\n"
    problems = lint(text, present)
    if problems:
        text += "\n## Report lint warnings\n\n" + "\n".join(f"- {p}" for p in problems) + "\n"
    return Report(kind=kind, window=w, markdown=text, present=present, lint_problems=problems)


PATTERN_TEXT = {
    "runaway-spike": "runaway spike",
    "runaway-leak": "runaway leak",
    "test-load": "test load",
    "many-processes": "many processes",
    "unknown-load": "load not measured (process walks cut short)",
}


def _groups_text(top_json: str | None, n: int = 3) -> str:
    try:
        groups = json.loads(top_json or "[]")
    except ValueError:
        return DASH
    parts = [f"{g['name']} {fb(g['footprint_u64'])} ×{g['n']}" for g in groups[:n]]
    return ", ".join(parts) or DASH


def _incidents_section(incs: list[dict], runaways: list[dict], cfg: Config) -> list[str]:
    rc = cfg.runaway
    md = [
        "## 6c. Pressure incidents and runaway processes",
        "",
        f"An incident is a stretch at {L_OS_PRESSURE} warning or critical, or with host CPU "
        f"averaging ≥ {rc.incident_cpu_percent:g}% over {rc.incident_cpu_window_s:g} s (macOS can "
        "report normal pressure while a runaway daemon pins the machine); stretches less than "
        f"{rc.incident_merge_gap_s:g} s apart are joined. A runaway is a process group — a root "
        "process and its same-family descendants, e.g. a pytest run and its xdist workers — whose "
        f"combined footprint reached {rc.spike_gb:g} GiB — a *spike* if it got there fast (from "
        f"half that size within {rc.spike_window_min:g} min, or {rc.spike_rate_gb_per_min:g} GiB/min "
        f"on average), else a *leak* — or that was tracked over {rc.leak_age_min:g} min, exceeded "
        f"{rc.leak_min_gb:g} GiB and grew by {rc.leak_growth_gb:g} GiB (*leak*). Both are kept "
        "permanently, beyond sample retention. *Pattern* names what was present during the "
        f"incident; it is {L_OBSERVATIONAL}, not an attribution.",
        "",
    ]
    if incs:
        rows = []
        for i in incs[:50]:
            refusals = f"{i.get('refusals_memory_pressure') or 0} / {i.get('refusals_total') or 0}"
            rows.append(
                [
                    f"`{i['start_ts'][:19]}`" + ("" if i.get("closed", True) else " (ongoing)"),
                    i.get("trigger") or "pressure",
                    fs(i.get("duration_s")),
                    fs(
                        i.get("warning_s")
                        if i.get("warning_s") is not None
                        else i.get("duration_s")
                    ),
                    LEVEL_NAMES.get(i.get("max_level"), str(i.get("max_level"))),
                    fp(i.get("max_cpu_avg"), 0),
                    fb(i.get("min_available_u64")),
                    fb(i.get("max_compressor_u64")),
                    fb(i.get("swapout_bytes_u64")),
                    f"{fn(i.get('max_pytest_runs'), 0)} / {fn(i.get('max_pytest_workers'), 0)}",
                    refusals,
                    PATTERN_TEXT.get(i.get("pattern") or "", i.get("pattern") or DASH),
                    _groups_text(i.get("top_groups_json")),
                ]
            )
        total = sum(i.get("duration_s") or 0 for i in incs)
        warn = sum(
            (i.get("warning_s") if i.get("warning_s") is not None else i.get("duration_s")) or 0
            for i in incs
        )
        crit = sum(i.get("critical_s") or 0 for i in incs)
        md += [
            f"{len(incs)} incident(s), {fs(total)} in total; {fs(warn)} at warning or worse, "
            f"{fs(crit)} critical.",
            "",
            table(
                [
                    "Start (UTC)",
                    "Trigger",
                    "Duration",
                    "at ≥ warning",
                    "Peak level",
                    f"max CPU ({rc.incident_cpu_window_s:g} s avg)",
                    f"min {L_AVAILABLE}",
                    "max compressor",
                    f"{L_SWAP_ACT} out",
                    "max pytest runs / workers",
                    "refusals (memory pressure / all)",
                    "Pattern",
                    "Largest groups at the worst moment (footprint)",
                ],
                rows,
            ),
            "",
        ]
    else:
        md += ["_No pressure incidents in this window._", ""]
    if runaways:
        rows = []
        for r in runaways[:50]:
            first, peak = r["first_seen_ts"], r["peak_ts"]
            dt_min = (clock.parse_utc(peak) - clock.parse_utc(first)) / 60
            growth = (r["peak_footprint_u64"] or 0) - (r["start_footprint_u64"] or 0)
            rate = f" ({fb(growth / dt_min)}/min)" if dt_min >= 1 and growth > 0 else ""
            tracked = clock.parse_utc(r["last_seen_ts"]) - clock.parse_utc(first)
            pyt = {1: "yes", 0: "no"}.get(r.get("is_pytest"), "unknown")
            rows.append(
                [
                    f"`{first[:19]}`",
                    f"{r['name']} (pid {r['root_pid']})",
                    r["kind"],
                    fb(r["peak_footprint_u64"]),
                    f"{fb(r['start_footprint_u64'])} → {fb(r['peak_footprint_u64'])}{rate}",
                    fs(tracked),
                    str(r.get("max_procs") or DASH),
                    pyt,
                    f"`{r['label']}`" if r.get("label") else DASH,
                ]
            )
        md += [
            "Runaway process groups:",
            "",
            table(
                [
                    "First seen (UTC)",
                    "Group",
                    "Kind",
                    "Peak footprint",
                    "Growth",
                    "Tracked for",
                    "Processes",
                    "pytest",
                    "Project",
                ],
                rows,
            ),
            "",
            "Backfilled rows (from before detection existed) see only processes that were "
            "stored at the time, so their sizes are lower bounds and pytest is unknown.",
            "",
        ]
    return md


def _rejections_section(rej: dict, gates: list[dict], cfg: Config) -> list[str]:
    lim = cfg.limiter
    md = [
        "## 3b. Limiter rejections",
        "",
        f"Limit: {lim.describe()} (`{lim.source}`, mode: {lim.mode}). A rejecting limiter denies the "
        "command before it exists and the agent retries later, so this cost is invisible to the job "
        f"wrapper. Each rejection is matched to the next job requested by the same Claude session "
        f"within {lim.backoff_window_min:g} min; the gap is that job's **{L_BACKOFF}** (included in "
        f"its queue wait). The matching is {L_OBSERVATIONAL}: an agent may have done other work meanwhile.",
        "",
    ]
    if not gates:
        return [*md, "_No rejections recorded in this window._", ""]
    delayed = rej["delayed_jobs"]
    b = [j["backoff_s"] for j in delayed]
    n = [j["rejections"] for j in delayed]
    md.append(
        table(
            ["Metric", "Value"],
            [
                ["Rejections (all reasons)", len(gates)],
                ["By reason", ", ".join(f"{k} {v}" for k, v in rej["by_reason"].items())],
                ["Sessions affected", rej["sessions"]],
                ["Jobs delayed by concurrency / memory-pressure rejections", len(delayed)],
                [
                    f"{L_BACKOFF} per delayed job p50 / p90",
                    f"{fs(cx.pct(b, 50))} / {fs(cx.pct(b, 90))}",
                ],
                ["Rejections per delayed job (median)", fn(cx.median(n), 1) if n else DASH],
                [
                    "Retry-type rejections with no later job (abandoned or retried elsewhere)",
                    rej["abandoned"],
                ],
            ],
        )
    )
    md.append("")
    return md


def _jobs_section(jobs: list[dict], cfg: Config | None = None) -> list[str]:
    md = ["## 3. Jobs by category", ""]
    if not jobs:
        return [*md, "_No wrapped jobs in this window._", ""]
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        by_cat[j["category"]].append(j)
    rows = []
    for cat, js in sorted(by_cat.items(), key=lambda kv: -len(kv[1])):
        q = [j["queue_s"] for j in js if j.get("queue_s") is not None]
        e = [j["exec_s"] for j in js if j.get("exec_s") is not None]
        t = [j["turnaround_s"] for j in js if j.get("turnaround_s") is not None]
        ivs = [iv for j in js if (iv := cx.job_interval(j))]
        outcomes = Counter(j.get("outcome") or "running" for j in js)
        rows.append(
            [
                cat,
                len(js),
                cx.max_concurrency(ivs),
                f"{fs(cx.pct(q, 50))} / {fs(cx.pct(q, 90))}",
                f"{fs(cx.pct(e, 50))} / {fs(cx.pct(e, 90))}",
                f"{fs(cx.pct(t, 50))} / {fs(cx.pct(t, 90))}",
                ", ".join(f"{k} {v}" for k, v in outcomes.most_common()),
            ]
        )
    md.append(
        table(
            [
                "Category",
                "Jobs",
                "Max concurrent",
                "Queue wait p50/p90 (incl. rejection back-off)",
                "Execution p50/p90",
                "Turnaround p50/p90",
                "Outcomes",
            ],
            rows,
        )
    )
    md += [
        "",
        "Queue wait = requested → granted when the limiter reports a `granted` event, "
        "otherwise requested → started, plus any rejection back-off (§3b). Per-job values; overlapping waits are not summed "
        f"(summed waits would be {L_QUEUE_OVERLAP}).",
        "",
    ]
    return md


def _weekly_sections(jobs, buckets, cov, top, containers, w, cfg: Config) -> list[str]:
    md: list[str] = []
    days = max(w.seconds / 86400.0, 1e-9)

    # 7. Turnaround decomposition ------------------------------------------------------
    md += ["## 7. Turnaround decomposition", ""]
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        by_cat[j["category"]].append(j)
    rows = []
    for cat, js in sorted(by_cat.items()):
        q = [j["queue_s"] for j in js if j.get("queue_s") is not None]
        e = [j["exec_s"] for j in js if j.get("exec_s") is not None]
        infra = [j for j in js if j.get("outcome") == "infra_failure"]
        mq, me = cx.median(q), cx.median(e)
        rows.append(
            [
                cat,
                len(js),
                fs(mq),
                fs(me),
                f"{len(infra)} ({fs(sum(j.get('turnaround_s') or 0 for j in infra))})",
                fp(100.0 * mq / (mq + me)) if (mq is not None and me and (mq + me) > 0) else DASH,
            ]
        )
    md.append(
        table(
            [
                "Category",
                "Jobs",
                "Median queue",
                "Median execution",
                "Infra failures (time)",
                "Queue share of median turnaround",
            ],
            rows,
        )
        if rows
        else "_No jobs._"
    )
    md += [
        "",
        f"**Summed queue delays across concurrent jobs overlap and are {L_QUEUE_OVERLAP}.** "
        "This report therefore shows per-job medians and the distribution of how many jobs were "
        "waiting at once, never a summed 'time saved' figure.",
        "",
    ]
    dist = cx.waiting_distribution(jobs)
    if dist:
        md.append(
            table(
                ["Jobs waiting simultaneously (at a request)", "Occurrences"],
                [[k, v] for k, v in dist.items()],
            )
        )
        md.append("")

    # 8. Resource-heavy jobs ------------------------------------------------------------
    md += ["## 8. Resource-heavy jobs", ""]
    heavy = sorted(
        jobs, key=lambda j: -((j.get("rusage_cpu_s") or 0) + (j.get("attributed_cpu_s") or 0))
    )[:15]
    if heavy:
        md.append(
            table(
                [
                    "Job",
                    "Category",
                    "Repo",
                    "Execution",
                    "CPU (rusage, exact)",
                    "CPU (sampled)",
                    f"peak {L_RSS}",
                    "Coverage confidence",
                ],
                [
                    [
                        j["job_id"][:8],
                        j["category"],
                        j.get("repo_label") or DASH,
                        fs(j.get("exec_s")),
                        fs(j.get("rusage_cpu_s")),
                        fs(j.get("attributed_cpu_s")),
                        fb(j.get("peak_rss_sum")),
                        fp(100 * j["coverage"], 0)
                        if j.get("coverage") is not None
                        else ("not sampled" if not j.get("sampled") else DASH),
                    ]
                    for j in heavy
                ],
            )
        )
        md += [
            "",
            "Coverage confidence = sampled CPU of the job's processes ÷ exact rusage CPU. Low values "
            "mean most work happened in short-lived processes between samples.",
        ]
    else:
        md.append("_No jobs._")
    md.append("")

    # 9. Offload candidates ------------------------------------------------------------
    o = cfg.offload
    cands = offload.rank(jobs, days, o)
    md += [
        "## 9. Ranked offload candidates",
        "",
        f"Every row is a **{L_CANDIDATE}**, not a demonstrated speedup. Local telemetry cannot predict "
        "remote performance; it only ranks what is worth testing remotely.",
        f"Weights: frequency {o.w_frequency}, queue delay {o.w_queue_delay}, resources {o.w_resource}, "
        f"setup overhead {o.w_setup_overhead}, dependency complexity {o.w_dependency}, OS/arch {o.w_os_arch}, "
        f"local coupling {o.w_local_coupling} (configurable in `[offload]`).",
        "",
    ]
    if cands:
        md.append(
            table(
                [
                    "Rank",
                    "Category",
                    "Score",
                    "Freq",
                    "Queue share",
                    "Resource share",
                    "Setup penalty",
                    "Dep. complexity",
                    "OS/arch",
                    "Local coupling",
                    "Unresolved",
                    "Status",
                ],
                [
                    [
                        i + 1,
                        c.category,
                        f"{c.score:.3f}",
                        c.factors["frequency"],
                        c.factors["queue_delay_share"],
                        c.factors["resource_share"],
                        c.factors["setup_overhead"],
                        c.factors["dependency_complexity"],
                        c.factors["os_arch_compatibility"],
                        c.factors["local_coupling"],
                        ", ".join(c.unresolved) or DASH,
                        L_CANDIDATE,
                    ]
                    for i, c in enumerate(cands)
                ],
            )
        )
    else:
        md.append("_No jobs to rank._")
    md.append("")

    # 10. Host comparison evidence ------------------------------------------------------
    sig = signatures(jobs, buckets, top)
    md += [
        "## 10. Host comparison evidence",
        "",
        f"Measured signatures (all {L_OBSERVATIONAL}; only the experiments below can support causal claims):",
        "",
        table(
            ["Signal", "Measured", "Reading"],
            [
                [
                    "CPU: share of hours with avg CPU ≥ 85%",
                    fp(sig["cpu_hot_share"]),
                    "high → CPU-limited signature",
                ],
                ["CPU: p90 of hourly avg CPU", fp(sig["cpu_p90"]), ""],
                [
                    f"Memory: time at {L_OS_PRESSURE} warning / critical",
                    f"{fs(sig['os_warn_s'])} / {fs(sig['os_crit_s'])}",
                    "the OS's own judgement",
                ],
                [
                    "Concurrency: max pytest runs / xdist workers seen",
                    f"{sig['max_pytest_runs'] if sig['max_pytest_runs'] is not None else DASH} / {sig['max_pytest_workers'] if sig['max_pytest_workers'] is not None else DASH}",
                    "counted by the collector",
                ],
                [
                    f"Memory: hours with {L_SWAP_ACT} > 0",
                    fp(sig["swap_active_share"]),
                    "high → memory-limited signature",
                ],
                [
                    f"Memory: total {L_SWAP_ACT} in/out",
                    f"{fb(sig['swapin_total'])} / {fb(sig['swapout_total'])}",
                    "",
                ],
                ["Memory: compressor growth (max − min)", fb(sig["compressor_growth"]), ""],
                [
                    "Disk: peak hourly read+write MB/s",
                    fn(sig["disk_peak_mbs"]),
                    f"host-level; attribution is {L_INFERENCE}",
                ],
                ["Queue: median per-job wait (all categories)", fs(sig["median_queue"]), ""],
                [
                    "Idle large processes (≈0 CPU, peak RSS ≥ 1 GiB)",
                    str(sig["idle_large"]),
                    "high → cleanup, not hardware",
                ],
            ],
        ),
        "",
        "**What this data can support:** which resource shows strain *while* jobs run, which job categories "
        "wait most, and what is resident in the background.",
        "",
        "**What it cannot support:** how much faster jobs would run with more RAM or on a second host. "
        "That requires the controlled comparison below.",
        "",
    ]

    # 11. Experiment plan --------------------------------------------------------------
    md += experiment_plan(sig, cfg.limiter.describe())
    return md


def _restarts_section(restarts: list[dict]) -> list[str]:
    md = [
        "## 6b. Before each restart",
        "",
        "Freezes on this machine end in a forced restart, so the final minutes before each boot "
        "change are the run-up to a possible freeze. *Collector silent before boot* is the time "
        "between the last sample and the next boot — an upper bound on how long the machine was "
        "too starved to sample (it also includes shutdown and boot time). All of this is "
        f"{L_OBSERVATIONAL}: it shows what was happening, not what caused the freeze.",
        "",
    ]
    for r in restarts:
        md += [
            f"### Restart at `{r['next_boot_utc']}` (last sample `{r['last_sample_utc']}`, "
            f"collector silent before boot: {fs(r['silent_before_boot_s'])})",
            "",
        ]
        rows = []
        for m in r["minutes"]:
            rows.append(
                [
                    m["minute"][11:16],
                    lvl(m["level"]),
                    fb(min(m["avail"]) if m["avail"] else None),
                    fb(max(m["compressor"]) if m["compressor"] else None),
                    fb(max(m["swap_used"]) if m["swap_used"] else None),
                    fb(m["swap_io"]) if m["swap_io_known"] else DASH,
                    f"{max(m['runs']) if m['runs'] else DASH} / {max(m['workers']) if m['workers'] else DASH}",
                    fn(_avg(m["cpu"]), 0),
                ]
            )
        md.append(
            table(
                [
                    "Minute (UTC)",
                    L_OS_PRESSURE,
                    f"min {L_AVAILABLE}",
                    "max compressor",
                    f"max {L_SWAP_OCC}",
                    f"{L_SWAP_ACT} (in+out)",
                    "pytest runs / workers",
                    "CPU avg %",
                ],
                rows,
            )
            if rows
            else "_No samples in the final minutes._"
        )
        if r["stalls"]:
            md += [
                "",
                "Collector stalls while awake (missed cycles) in this run-up: "
                + ", ".join(f"{fs(g.get('gap_s'))} at `{g.get('to_utc')}`" for g in r["stalls"]),
            ]
        if r["top"]:
            md += [
                "",
                f"Largest process groups at the last process sample ({L_RSS}; footprint = phys_footprint sum):",
                "",
                table(
                    ["Process name", "Processes", L_RSS, "footprint sum"],
                    [[t["name"], t["n"], fb(t["rss"]), fb(t["fp"])] for t in r["top"]],
                ),
            ]
        md.append("")
    return md


def signatures(jobs, buckets, top) -> dict:
    hourly_cpu = [_avg(b.cpu) for b in buckets if b.cpu]
    swap_hours = [b for b in buckets if b.have_swap_delta]
    comp = [c for b in buckets for c in b.compressor]
    disk = [((b.disk_r + b.disk_w) / b.dt / 1e6) for b in buckets if b.have_disk_delta and b.dt]
    return {
        "cpu_hot_share": (100.0 * sum(1 for c in hourly_cpu if c >= 85) / len(hourly_cpu))
        if hourly_cpu
        else None,
        "cpu_p90": cx.pct(hourly_cpu, 90),
        "swap_active_share": (
            100.0 * sum(1 for b in swap_hours if (b.swapin + b.swapout) > 0) / len(swap_hours)
        )
        if swap_hours
        else None,
        "swapin_total": sum(b.swapin for b in swap_hours) if swap_hours else None,
        "swapout_total": sum(b.swapout for b in swap_hours) if swap_hours else None,
        "compressor_growth": (max(comp) - min(comp)) if comp else None,
        "disk_peak_mbs": max(disk) if disk else None,
        "median_queue": cx.median([j["queue_s"] for j in jobs if j.get("queue_s") is not None]),
        "os_warn_s": sum(b.os_warn_s for b in buckets),
        "os_crit_s": sum(b.os_crit_s for b in buckets),
        "max_pytest_runs": max(
            (max(b.pytest_runs) for b in buckets if b.pytest_runs), default=None
        ),
        "max_pytest_workers": max(
            (max(b.pytest_workers) for b in buckets if b.pytest_workers), default=None
        ),
        "idle_large": sum(
            1 for t in top if t["cpu_s"] < 1.0 and (t["peak_rss_sum"] or 0) >= 1024**3
        ),
    }


def experiment_plan(
    sig: dict | None = None, limit: str = "8 concurrent runs × 2 xdist workers"
) -> list[str]:
    sig = sig or {}
    return [
        "## Proposed next experiment (controlled comparison, run manually)",
        "",
        f"agentprof only measures. Nothing here raises the pytest limit beyond the current {limit}, kills processes, or "
        "changes resource limits. Run each cell ≥ 5 times in A-B-B-A-A-B order on a clean `git status` "
        "at the same HEAD; report median and IQR, not mean.",
        "",
        table(
            ["Cell", "Condition", "What it shows", "Status"],
            [
                [
                    "E1 Baseline",
                    f"Representative pytest job set at the existing allowed concurrency ({limit}), Docker services up",
                    "Reference point",
                    "not yet run",
                ],
                [
                    "E2 Isolated",
                    "Same jobs, serial (limit 1), no Docker services",
                    "Per-job best case; contention vs inherent",
                    "not yet run",
                ],
                [
                    "E3 No-Docker",
                    "E1 with Docker services stopped",
                    "Shared-dependency bottleneck share",
                    "not yet run",
                ],
                [
                    "E4 Cold-cache",
                    "E2 immediately after reboot",
                    "How much warm caches hide",
                    "not yet run",
                ],
                [
                    "E5 Memory-headroom",
                    "E1 plus a manually started, plainly visible allocation (e.g. 40 GB)",
                    "Whether turnaround degrades with compressor/swap activity at equal CPU",
                    "not yet run",
                ],
            ],
        ),
        "",
        "Decision table (measured values from this report where available):",
        "",
        table(
            ["Signature", "Diagnosis", "Measured so far"],
            [
                [
                    "E1 queue delay high + CPU near 100% + E2 faster per job",
                    "CPU-limited: more cores (second host) helps more than RAM",
                    f"CPU p90 {fp(sig.get('cpu_p90'))}, median queue {fs(sig.get('median_queue'))}",
                ],
                [
                    "Compressor growth, swap-in deltas > 0, CPU not saturated, E5 degrades",
                    "Memory-limited: more RAM (or fewer resident processes)",
                    f"compressor growth {fb(sig.get('compressor_growth'))}, swap-active hours {fp(sig.get('swap_active_share'))}, "
                    f"time at critical {fs(sig.get('os_crit_s'))}",
                ],
                [
                    "Disk MB/s high during jobs, CPU moderate, large read+write time deltas",
                    "Disk contention",
                    f"peak disk {fn(sig.get('disk_peak_mbs'))} MB/s",
                ],
                [
                    "Queue delay concentrated on Docker/DB categories while CPU idle",
                    "Shared dependency bottleneck: offload the service or category",
                    "see §7",
                ],
                [
                    "Long-lived ~0 CPU large-RSS processes; high unattributed usage",
                    "Idle/abandoned processes: cleanup, not hardware",
                    f"{sig.get('idle_large', DASH)} idle large process groups",
                ],
                [
                    "No signature (all cells similar)",
                    f"The current limit ({limit}) may be conservative for stability reasons not visible in metrics",
                    DASH,
                ],
            ],
        ),
        "",
    ]
