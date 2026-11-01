"""§I.13 report lint + golden-file snapshots for daily/weekly reports.

Regenerate goldens with: ``UPDATE_GOLDEN=1 pytest tests/test_report.py``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentprof import clock, config
from agentprof.analysis import report

GOLDEN = Path(__file__).parent / "golden"
NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
S = 1_000_000_000


def ts(dt: datetime) -> str:
    return clock.format_utc(int(dt.timestamp() * S))


def seed(store) -> None:
    c = store.conn
    c.execute("INSERT OR REPLACE INTO meta VALUES ('logical_cpus', '10')")
    c.execute("INSERT OR REPLACE INTO meta VALUES ('machine_model', 'TestMac1,1')")
    start = NOW - timedelta(hours=3)
    store.begin()
    swapin = compress = dr = dw = 0
    boot2 = int((start + timedelta(seconds=10_150)).timestamp())
    for i in range(0, 3 * 3600, 5):
        t = start + timedelta(seconds=i)
        if 3600 <= i < 3600 + 600:
            continue  # a 10-minute sleep gap
        if 9600 <= i < 10_200:
            continue  # frozen: no samples, then a forced restart (boot 2)
        hot = 7200 <= i < 9600
        crit = 9300 <= i < 9600
        edge = 9000 <= i < 9600
        swapin += (4 * 2**20) if hot else 0
        compress += 2000 if hot else 10
        dr += 5_000_000
        dw += 9_000_000
        store.insert_host_sample(
            {
                "ts_utc": ts(t),
                "mono_ns": i * S,
                "seq": i,
                "boot_id": 1 if i < 9600 else boot2,
                "os_pressure_level": 4 if crit else (2 if hot else 1),
                "pytest_runs": 8 if edge else 2,
                "pytest_workers": 16 if edge else 2,
                "cpu_percent": 92.0 if hot else 35.0,
                "cpu_percent_max_core": 100.0,
                "mem_total_u64": 64 * 2**30,
                "mem_available_u64": (6 if hot else 24) * 2**30,
                "swap_total_u64": 9 * 2**30,
                "swap_used_u64": 8 * 2**30,
                "swapin_bytes_cum_u64": swapin,
                "swapout_bytes_cum_u64": swapin // 2,
                "compressor_bytes_u64": (14 if hot else 10) * 2**30,
                "compress_cum_u64": compress,
                "disk_read_bytes_cum_u64": dr,
                "disk_write_bytes_cum_u64": dw,
                "disk_read_ms_cum_u64": i,
                "disk_write_ms_cum_u64": i,
                "pressure_index": 60.0 if hot else 15.0,
                "pressure_source": "heuristic",
            }
        )
        store.insert_coverage(
            {
                "ts_utc": ts(t),
                "mono_ns": i * S,
                "cycle_ms": 20 + (i % 7),
                "self_cpu_percent_since_start": 0.6,
                "self_rss_u64": 90 * 2**20,
                "docker_ok": 1 if i % 15 == 0 else None,
            }
        )
    store.insert_coverage(
        {
            "ts_utc": ts(start + timedelta(seconds=4200)),
            "mono_ns": 4200 * S,
            "gaps_json": '[{"kind": "gap", "cause": "sleep", "gap_s": 600.0, "asleep_s": 600.0, '
            f'"from_utc": "{ts(start + timedelta(seconds=3595))}", "to_utc": "{ts(start + timedelta(seconds=4200))}"}}]',
        }
    )
    # Jobs: 6 pytest (queued), 2 dotnet-build, 1 infra failure.
    jobs = []
    for k in range(9):
        cat = "pytest" if k < 6 else ("dotnet-build" if k < 8 else "pytest")
        req = start + timedelta(minutes=120 + k * 2)
        wait = 0.2 if k < 2 else 30.0 + k
        run = 90.0 if cat == "pytest" else 200.0
        outcome = "infra_failure" if k == 8 else ("failure" if k == 3 else "success")
        jid = f"{k:08d}-0000-4000-8000-000000000000"
        jobs.append(jid)
        sta = req + timedelta(seconds=wait)
        fin = sta + timedelta(seconds=run)
        r_ns = int((req - start).total_seconds() * S)
        c.execute(
            "INSERT INTO job (job_id, host_id, requested_ts_utc, requested_mono_ns, started_ts_utc, started_mono_ns, "
            "finished_ts_utc, finished_mono_ns, outcome, exit_code, category, repo_label, pgid, "
            "rusage_children_user_s, rusage_children_sys_s, limiter_wait_s) VALUES (?, 'test-host', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'duxre', ?, ?, ?, ?)",
            (
                jid,
                ts(req),
                r_ns,
                ts(sta),
                r_ns + int(wait * S),
                ts(fin),
                r_ns + int((wait + run) * S),
                outcome,
                0 if outcome == "success" else (127 if k == 8 else 1),
                cat,
                1000 + k,
                run * 2.0,
                run * 0.2,
                wait,
            ),
        )
        for j in range(0, int(run), 5):
            t = sta + timedelta(seconds=j)
            store.insert_process_samples(
                [
                    {
                        "ts_utc": ts(t),
                        "mono_ns": 0,
                        "boot_id": 1,
                        "pid": 1000 + k,
                        "ctime_mono_ns": k,
                        "pgid": 1000 + k,
                        "name": "python3.12" if cat == "pytest" else "dotnet",
                        "cpu_user_s": j * 1.5,
                        "cpu_system_s": j * 0.1,
                        "rss_u64": 800 * 2**20,
                        "phys_footprint_u64": 500 * 2**20,
                        "job_id": jid,
                        "attribution": "pgid",
                        "uss_sampled": 0,
                    }
                ]
            )
    for i in range(0, 3 * 3600, 60):
        t = start + timedelta(seconds=i)
        store.insert_process_samples(
            [
                {
                    "ts_utc": ts(t),
                    "mono_ns": 0,
                    "boot_id": 1,
                    "pid": 50,
                    "ctime_mono_ns": 1,
                    "pgid": 50,
                    "name": "com.apple.Virtualization.VirtualMachine",
                    "cpu_user_s": i * 0.05,
                    "cpu_system_s": 0,
                    "rss_u64": 4 * 2**30,
                    "phys_footprint_u64": 6 * 2**30,
                    "attribution": "none",
                    "uss_sampled": 0,
                },
                {
                    "ts_utc": ts(t),
                    "mono_ns": 0,
                    "boot_id": 1,
                    "pid": 60,
                    "ctime_mono_ns": 1,
                    "pgid": 60,
                    "name": "2.1.309",
                    "cpu_user_s": i * 0.01,
                    "cpu_system_s": 0,
                    "rss_u64": 700 * 2**20,
                    "phys_footprint_u64": 400 * 2**20,
                    "attribution": "none",
                    "uss_sampled": 0,
                },
                {
                    "ts_utc": ts(t),
                    "mono_ns": 0,
                    "boot_id": 1,
                    "pid": 70,
                    "ctime_mono_ns": 1,
                    "pgid": 70,
                    "name": "idle-server",
                    "cpu_user_s": 0.1,
                    "cpu_system_s": 0,
                    "rss_u64": 2 * 2**30,
                    "phys_footprint_u64": 2 * 2**30,
                    "attribution": "none",
                    "uss_sampled": 0,
                },
            ]
        )
        if i % 15 == 0:
            store.insert_container_samples(
                [
                    {
                        "ts_utc": ts(t),
                        "mono_ns": 0,
                        "container_id": "abc",
                        "container_name": "pg-main",
                        "image": "postgis/postgis",
                        "cpu_percent": 3.0 + (i % 5),
                        "mem_usage_u64": 300 * 2**20,
                    }
                ]
            )
    # Limiter rejections: pytest jobs 2-4 belong to one session and were each rejected twice
    # (90 s and 30 s before their request); plus a workers rejection and one abandoned attempt.
    c.execute(
        "UPDATE job SET claude_session_hash='sess000000aa' WHERE job_id IN (?, ?, ?)",
        tuple(jobs[2:5]),
    )
    gid = 0
    for k in (2, 3, 4):
        req_s = (120 + k * 2) * 60
        for before in (90, 30):
            gid += 1
            t = start + timedelta(seconds=req_s - before)
            c.execute(
                "INSERT INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, reason, category, "
                "claude_session_hash, running, limit_value, source) VALUES (?, 'test-host', ?, ?, 'rejected', "
                "'concurrency', 'pytest', 'sess000000aa', 8, 8, 'pytest-guard')",
                (f"{gid:08d}-1111-4000-8000-000000000000", ts(t), (req_s - before) * S),
            )
    for gid, reason, sec in ((90, "workers", 7300), (91, "concurrency", 10500)):
        c.execute(
            "INSERT INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, reason, category, "
            "claude_session_hash, source) VALUES (?, 'test-host', ?, ?, 'rejected', ?, 'pytest', "
            "'sess000000bb', 'pytest-guard')",
            (
                f"{gid:08d}-1111-4000-8000-000000000000",
                ts(start + timedelta(seconds=sec)),
                sec * S,
                reason,
            ),
        )
    stall_from, stall_to = ts(start + timedelta(seconds=9525)), ts(start + timedelta(seconds=9550))
    store.insert_coverage(
        {
            "ts_utc": stall_to,
            "mono_ns": 9550 * S,
            "gaps_json": '[{"kind": "gap", "cause": "missed_cycles", "gap_s": 25.0, "asleep_s": 0.0, '
            f'"from_utc": "{stall_from}", "to_utc": "{stall_to}"}}]',
        }
    )
    store.log("warn", "docker", "docker ok -> unavailable", {"reason": "x"})
    store.commit()


@pytest.fixture
def seeded(store, monkeypatch):
    monkeypatch.setattr(clock, "utc_now", lambda: "2026-10-31T12:00:00.000000Z")
    seed(store)
    return store


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_report_lint_clean(seeded, kind):
    rep = report.build(seeded.conn, config.load(), kind=kind, now=NOW)
    assert rep.lint_problems == [], rep.lint_problems
    assert "Report lint warnings" not in rep.markdown
    for flag in ("memory", "pressure", "rss_sum", "docker", "swap", "queue", "rejections"):
        assert flag in rep.present


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_golden(seeded, kind):
    rep = report.build(seeded.conn, config.load(), kind=kind, now=NOW)
    path = GOLDEN / f"{kind}.md"
    if os.environ.get("UPDATE_GOLDEN") == "1" or not path.exists():
        path.parent.mkdir(exist_ok=True)
        path.write_text(rep.markdown)
    assert rep.markdown == path.read_text()


def test_weekly_contents(seeded):
    md = report.build(seeded.conn, config.load(), kind="weekly", now=NOW).markdown
    assert "candidate for an experiment" in md
    assert "NOT user wall-clock saved" in md
    assert "## Proposed next experiment" in md and "E5 Memory-headroom" in md
    assert "infra_failure" in md or "Infra failures" in md
    # Docker VM and containers adjacent, never summed into a total.
    assert "never summed" in md and "total docker" not in md.lower()


def test_rejection_backoff_attribution(seeded):
    md = report.build(seeded.conn, config.load(), kind="daily", now=NOW).markdown
    sec = md.split("## 3b. Limiter rejections", 1)[1].split("## 4.", 1)[0]
    assert "| Rejections (all reasons) | 8 |" in sec
    assert "| By reason | concurrency 7, workers 1 |" in sec
    assert "| Jobs delayed by concurrency / memory-pressure rejections | 3 |" in sec
    assert "| rejection back-off per delayed job p50 / p90 | 90.0 s / 90.0 s |" in sec
    assert "| Rejections per delayed job (median) | 2.0 |" in sec
    assert "abandoned or retried elsewhere) | 1 |" in sec
    assert "8 concurrent runs × 2 xdist workers" in sec


def test_memory_pressure_rejection_counts_as_backoff(store):
    """A memory_pressure refusal delays the next job from the same session like concurrency."""
    from agentprof.analysis import correlate as cx

    job = {
        "job_id": "j",
        "category": "pytest",
        "claude_session_hash": "s",
        "requested_mono_ns": 100 * S,
        "requested_ts_utc": ts(NOW),
        "limiter_wait_s": 0.5,
    }
    gate = {
        "id": 1,
        "reason": "memory_pressure",
        "category": "pytest",
        "claude_session_hash": "s",
        "mono_ns": 40 * S,
        "ts_utc": ts(NOW - timedelta(seconds=60)),
    }
    other = {**gate, "id": 2, "reason": "workers"}
    res = cx.attach_rejection_backoff([job], [gate, other], window_s=900)
    assert job["backoff_s"] == 60.0 and job["rejections"] == 1 and job["queue_s"] == 60.5
    assert res["by_reason"] == {"memory_pressure": 1, "workers": 1}


def test_restart_forensics(seeded):
    md = report.build(seeded.conn, config.load(), kind="daily", now=NOW).markdown
    sec = md.split("## 6b. Before each restart", 1)[1].split("## Metric availability", 1)[0]
    assert "collector silent before boot: 9.2 min" in sec  # last sample 9595 s, boot at 10150 s
    assert "| 11:39 | critical |" in sec, "final minute before the freeze at critical"
    assert "| 8 / 16 |" in sec, "pytest runs / workers at the edge"
    assert "Collector stalls while awake" in sec and "25.0 s" in sec
    assert "com.apple.Virtualization.VirtualMachine" in sec
    assert "macOS pressure level warning or worse" in md


def test_lint_detects_missing_labels_and_causal_language():
    problems = report.lint("# r\nsome text\n", {"memory", "rss_sum", "offload"})
    assert any("available memory (estimate)" in p for p in problems)
    assert any("RSS sum (upper bound)" in p for p in problems)
    assert any("candidate for an experiment" in p for p in problems)
    bad = "available memory (estimate)\nThis proves a 2x speedup.\n## Proposed next experiment\nproves"
    assert any("causal" in p for p in report.lint(bad, {"memory"}))


def test_empty_db_report_is_still_lint_clean(store):
    rep = report.build(store.conn, config.load(), kind="weekly", now=NOW)
    assert rep.lint_problems == []
    assert "No wrapped jobs" in rep.markdown
