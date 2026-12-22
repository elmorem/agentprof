"""Pressure incidents: detection, merging, enrichment, durable storage, backfill."""

from __future__ import annotations

import json

from agentprof import clock, config
from agentprof.analysis import incidents

GIB = 1024**3
T0 = 1_800_000_000.0
NS = 1_000_000_000


def ts(epoch: float) -> str:
    return clock.format_utc(int(epoch * NS))


def add_samples(store, levels: list[int], *, start=T0, boot=1, runs=2, swap0=0, cpu=None):
    """One host sample every 5 s with the given pressure levels; swap-out grows 1 MiB while
    at warning or worse. Returns the epoch after the last sample."""
    swap = swap0
    store.begin()
    for i, level in enumerate(levels):
        t = start + 5 * i
        swap += 2**20 if level >= 2 else 0
        store.insert_host_sample(
            {
                "ts_utc": ts(t),
                "mono_ns": int(t * NS),
                "seq": i,
                "boot_id": boot,
                "os_pressure_level": level,
                "pytest_runs": runs,
                "pytest_workers": runs * 2,
                "cpu_percent": cpu[i] if cpu is not None else 30.0,
                "mem_available_u64": (12 if level >= 2 else 22) * GIB - i,
                "compressor_bytes_u64": (30 if level >= 2 else 12) * GIB,
                "swapin_bytes_cum_u64": 0,
                "swapout_bytes_cum_u64": swap,
            }
        )
    store.commit()
    return start + 5 * len(levels)


def test_detect_merges_close_stretches_and_splits_far_ones(store):
    cfg = config.load()
    # warning 30 s, normal 60 s (< 120 s gap: same incident), warning 10 s incl. critical,
    # normal 300 s (> gap), warning 15 s, normal 300 s.
    levels = [1] * 2 + [2] * 6 + [1] * 12 + [2, 4] + [1] * 60 + [2] * 3 + [1] * 60
    add_samples(store, levels)
    found = incidents.detect(store.conn, cfg)
    assert len(found) == 2
    a, b = found
    assert a["start_ts"] == ts(T0 + 10) and a["max_level"] == 4
    assert a["duration_s"] == 8 * 5 and a["critical_s"] == 5
    assert a["span_s"] == 19 * 5
    assert a["swapout_bytes_u64"] == 8 * 2**20, "swap delta across the whole incident"
    assert a["max_compressor_u64"] == 30 * GIB and a["max_pytest_runs"] == 2
    assert a["closed"] and b["closed"]
    assert b["duration_s"] == 15


def test_open_incident_is_not_closed_and_boot_change_splits(store):
    cfg = config.load()
    t = add_samples(store, [2] * 4, boot=1)
    add_samples(store, [2] * 4, start=t, boot=2)  # restart: never joined across boots
    found = incidents.detect(store.conn, cfg)
    assert [f["boot_id"] for f in found] == [1, 2]
    assert found[0]["swapout_bytes_u64"] is None, "no baseline sample before it"
    assert not found[1]["closed"], "still at warning at the newest sample"


def test_enrich_counts_refusals_top_groups_and_pattern(store):
    cfg = config.load()
    add_samples(store, [1] * 3 + [2] * 10 + [1] * 40, runs=5)
    store.begin()
    for k, reason in enumerate(["memory_pressure", "memory_pressure", "workers"]):
        store.conn.execute(
            "INSERT INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, reason, "
            "category) VALUES (?, 'test-host', ?, 0, 'rejected', ?, 'pytest')",
            (f"a{k}", ts(T0 + 20 + k), reason),
        )
    store.conn.execute(  # a watchdog warning refuses nothing: not a refusal
        "INSERT INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, reason, "
        "category) VALUES ('w1', 'test-host', ?, 0, 'warned', 'other', 'pytest')",
        (ts(T0 + 25),),
    )
    worst = ts(T0 + 5 * 12)
    for pid, name, gb in [(1, "Python", 9), (2, "Python", 6), (3, "2.1.307", 5)]:
        store.conn.execute(
            "INSERT INTO process_sample (ts_utc, mono_ns, host_id, boot_id, pid, ctime_mono_ns, "
            "pgid, name, phys_footprint_u64, attribution) VALUES (?, 0, 'test-host', 1, ?, 0, 0, "
            "?, ?, 'none')",
            (worst, pid, name, gb * GIB),
        )
    store.commit()
    # A daemon row stored on its own just before the worst moment (sysprocs, pgid -1) must
    # not replace the full scan as "the" sample (12-22: mds_stores alone was listed).
    store.begin()
    store.conn.execute(
        "INSERT INTO process_sample (ts_utc, mono_ns, host_id, boot_id, pid, ctime_mono_ns, "
        "pgid, name, rss_u64, attribution) VALUES (?, 0, 'test-host', 1, 99, 0, -1, "
        "'mds_stores', ?, 'none')",
        (ts(T0 + 5 * 12 + 4), GIB // 4),
    )
    store.commit()
    (inc,) = incidents.detect(store.conn, cfg)
    assert inc["worst_ts"] == worst
    inc["worst_ts"] = ts(T0 + 5 * 12 + 45)  # worst moment 45 s after the full scan
    incidents.enrich(store.conn, inc)
    assert inc["refusals_total"] == 3 and inc["refusals_memory_pressure"] == 2
    top = json.loads(inc["top_groups_json"])
    assert top[0] == {"name": "Python", "footprint_u64": 15 * GIB, "n": 2}
    assert [g["name"] for g in top] == ["Python", "2.1.307", "mds_stores"]
    assert inc["pattern"] == "test-load"

    store.begin()
    store.upsert_runaways(
        [
            {
                "root_pid": 1,
                "root_ctime_ns": 0,
                "name": "Python",
                "kind": "spike",
                "first_seen_ts": ts(T0 + 30),
                "flagged_ts": ts(T0 + 40),
                "peak_ts": ts(T0 + 50),
                "last_seen_ts": ts(T0 + 70),
                "peak_footprint_u64": 60 * GIB,
                "source": "live",
            }
        ]
    )
    store.commit()
    incidents.enrich(store.conn, inc)
    assert inc["pattern"] == "runaway-spike" and json.loads(inc["runaway_ids_json"]) == [1]


def test_materialize_stores_closed_incidents_once(store):
    cfg = config.load()
    t = add_samples(store, [2] * 4 + [1] * 40)
    add_samples(store, [2] * 4, start=t)  # second incident still open
    assert incidents.materialize(store, cfg) == 1
    assert incidents.materialize(store, cfg) == 0, "nothing new; no duplicates"
    rows = store.conn.execute("SELECT start_ts, pattern FROM pressure_incident").fetchall()
    assert [r[0] for r in rows] == [ts(T0)]
    add_samples(store, [1] * 40, start=t + 20)
    assert incidents.materialize(store, cfg) == 1
    assert store.conn.execute("SELECT COUNT(*) FROM pressure_incident").fetchone()[0] == 2


def test_incidents_and_runaways_survive_retention_and_size_cap(store):
    cfg = config.load()
    add_samples(store, [2] * 4 + [1] * 40, start=T0 - 40 * 86400)
    incidents.materialize(store, cfg)
    from datetime import UTC, datetime

    store.prune(
        now=datetime.fromtimestamp(T0, UTC),
        retention_days_samples=14,
        retention_days_jobs=90,
        retention_days_log=30,
        max_db_mb=1,
        vacuum=True,
    )
    assert store.conn.execute("SELECT COUNT(*) FROM host_sample").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM pressure_incident").fetchone()[0] == 1


def test_backfill_replays_process_history_once(store):
    cfg = config.load()
    add_samples(store, [1] * 3 + [2] * 6 + [1] * 40)
    store.begin()
    for i, gb in enumerate([1, 3, 30, 60, 50]):
        store.conn.execute(
            "INSERT INTO process_sample (ts_utc, mono_ns, host_id, boot_id, pid, ppid, "
            "ctime_mono_ns, pgid, name, phys_footprint_u64, attribution) "
            "VALUES (?, 0, 'test-host', 1, 77, 1, ?, 77, 'Python', ?, 'none')",
            (ts(T0 + 10 + 5 * i), int(T0 * NS), gb * GIB),
        )
    store.commit()
    done = incidents.backfill_once(store, cfg)
    assert done == {"runaways": 1, "incidents": 1}
    r = dict(store.conn.execute("SELECT * FROM runaway").fetchone())
    assert r["kind"] == "spike" and r["source"] == "backfill" and r["is_pytest"] is None
    assert r["peak_footprint_u64"] == 60 * GIB
    pattern = store.conn.execute("SELECT pattern FROM pressure_incident").fetchone()[0]
    assert pattern == "runaway-spike"
    assert incidents.backfill_once(store, cfg) is None, "runs once per database"


def test_load_merges_stored_and_unstored(store):
    cfg = config.load()
    t = add_samples(store, [2] * 4 + [1] * 40)
    incidents.materialize(store, cfg)
    add_samples(store, [2] * 3, start=t)  # ongoing, not stored
    got = incidents.load(store.conn, cfg, ts(T0 - 60), ts(t + 3600))
    assert [g["closed"] for g in got] == [True, False]
    assert got[1]["pattern"] == "many-processes"


def test_readonly_db_without_new_tables_still_reports(ap_home):
    """A report against a database the collector has not migrated yet must not fail."""
    import sqlite3

    from agentprof import paths
    from agentprof.store import Store

    s = Store.open(paths.db_path(), host_id="test-host")
    add_samples(s, [2] * 4 + [1] * 40)
    s.conn.execute("DROP TABLE runaway")
    s.conn.execute("DROP TABLE pressure_incident")
    s.close()
    ro = Store.open_readonly(paths.db_path())
    try:
        got = incidents.load(ro.conn, config.load(), ts(T0 - 60), ts(T0 + 3600))
        assert len(got) == 1 and got[0]["pattern"] == "many-processes"
        assert incidents.load_runaways(ro.conn, ts(T0 - 60), ts(T0 + 3600)) == []
    finally:
        ro.close()
    assert isinstance(ro.conn, sqlite3.Connection)


def test_report_and_cli_show_runaways(store, capsys):
    import time
    from datetime import UTC, datetime

    from agentprof import cli
    from agentprof.analysis import report

    cfg = config.load()
    t0 = float(int(time.time()) - 3 * 3600)  # recent: the CLI window ends at the real now
    add_samples(store, [1] * 3 + [2] * 6 + [1] * 40, start=t0, runs=1)
    store.begin()
    store.upsert_runaways(
        [
            {
                "root_pid": 9380,
                "root_ctime_ns": 1,
                "name": "Python",
                "kind": "leak",
                "is_pytest": 1,
                "label": "duxre/dash-agents-8",
                "first_seen_ts": ts(t0 - 1800),
                "flagged_ts": ts(t0 - 600),
                "peak_ts": ts(t0 + 30),
                "last_seen_ts": ts(t0 + 40),
                "start_footprint_u64": 2 * GIB,
                "peak_footprint_u64": 32 * GIB,
                "max_procs": 3,
                "source": "live",
            }
        ]
    )
    store.commit()
    incidents.materialize(store, cfg)
    rep = report.build(
        store.conn, cfg, since=ts(t0 - 3600), now=datetime.fromtimestamp(t0 + 3600, UTC)
    )
    md = rep.markdown
    assert "## 6c. Pressure incidents and runaway processes" in md
    assert "| runaway leak |" in md and "`duxre/dash-agents-8`" in md
    assert "2.00 GiB → 32.00 GiB" in md and "| yes |" in md
    assert rep.lint_problems == []

    assert cli.main(["incidents", "--since", ts(t0 - 3600), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["incidents"][0]["pattern"] == "runaway-leak"
    assert out["runaways"][0]["label"] == "duxre/dash-agents-8"


def test_sustained_cpu_saturation_is_an_incident_even_at_normal_pressure(store):
    """fseventsd (root) at ~19 GB pinned the CPU for 8 minutes while macOS said 'normal'."""
    cfg = config.load()
    n = 12 * 20  # 20 minutes of samples
    cpu = [30.0] * n
    for i in range(36, 36 + 96):  # 8 minutes at 95 %
        cpu[i] = 95.0
    for i in range(180, 186):  # a 30-second burst: not sustained, must not count
        cpu[i] = 100.0
    add_samples(store, [1] * n, cpu=cpu)
    found = incidents.detect(store.conn, cfg)
    assert len(found) == 1
    inc = found[0]
    assert inc["trigger"] == "cpu" and inc["max_level"] == 1 and inc["warning_s"] == 0
    assert inc["max_cpu_avg"] == 95.0
    # The rolling 3-minute mean crosses 90 % after ~2.8 min of saturation and stays above it
    # until ~0.3 min after it ends.
    assert 5 * 60 <= inc["duration_s"] <= 6.5 * 60

    both = incidents.detect(store.conn, cfg, after_utc=ts(T0 + 5 * 150))
    assert both == [], "a short burst after the window never starts an incident"


def test_cpu_window_is_warm_at_the_materialize_boundary(store):
    cfg = config.load()
    cpu = [95.0] * 100
    add_samples(store, [1] * 100, cpu=cpu)
    # Starting detection mid-stretch still sees a full window of history before after_utc.
    found = incidents.detect(store.conn, cfg, after_utc=ts(T0 + 5 * 60))
    assert len(found) == 1 and found[0]["start_ts"] == ts(T0 + 5 * 61)


def test_pattern_is_unknown_load_when_no_walk_completed(store):
    # Under heavy swap every process walk may be cut short; the pytest counts are then NULL
    # and the incident must not be labelled "many-processes" (a guess) or as low test load.
    base = {"start_ts": "2026-12-05T10:27:00Z", "end_ts": "2026-12-05T11:17:00Z", "worst_ts": None}
    inc = incidents.enrich(store.conn, {**base, "max_pytest_runs": None})
    assert inc["pattern"] == "unknown-load"
    inc = incidents.enrich(store.conn, {**base, "max_pytest_runs": 1})
    assert inc["pattern"] == "many-processes"
