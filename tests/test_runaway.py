"""Runaway-group detection: grouping, spike vs leak, upgrades, expiry, store merging."""

from __future__ import annotations

from agentprof.config import RunawayConfig
from agentprof.sampler.runaway import (
    ABSENT_EXPIRE_S,
    ProcRec,
    RunawayTracker,
    describe_cwd,
    group_procs,
)

GIB = 1024**3
T0 = 1_800_000_000.0
NS = 1_000_000_000


def ts(epoch: float) -> str:
    from agentprof import clock

    return clock.format_utc(int(epoch * NS))


def pytest_tree(parent_gb: float, w1_gb: float, w2_gb: float) -> list[ProcRec]:
    """claude (2.1.307) -> zsh -> pytest Python -> two Python xdist workers."""
    c0 = int((T0 - 3600) * NS)
    return [
        ProcRec(10, 1, c0, "2.1.307", int(0.7 * GIB)),
        ProcRec(20, 10, c0, "zsh", 2 * 1024**2),
        ProcRec(30, 20, int(T0 * NS), "Python", int(parent_gb * GIB), 3),
        ProcRec(31, 30, int(T0 * NS), "Python", int(w1_gb * GIB), 140),
        ProcRec(32, 30, int(T0 * NS), "Python", int(w2_gb * GIB), 9),
    ]


def test_grouping_joins_same_family_descendants_only():
    procs = [
        *pytest_tree(1, 2, 3),
        ProcRec(40, 1, 0, "com.apple.Virtualization.VirtualMachine", 6 * GIB),
        ProcRec(50, 1, 0, "iTerm2", 3 * GIB),
        ProcRec(51, 50, 0, "zsh", 1 * 1024**2),  # too small to matter
    ]
    groups = group_procs(procs)
    by_root = {k[0]: v for k, v in groups.items()}
    assert by_root[30]["n"] == 3 and by_root[30]["footprint"] == 6 * GIB
    assert by_root[30]["pids"] == {30, 31, 32}
    assert 10 in by_root and 20 not in by_root  # zsh below the member floor
    assert 40 not in by_root, "the Docker VM is never a runaway"
    assert 50 in by_root and 51 not in by_root


def test_fast_growth_is_a_spike_and_logged_once():
    tr = RunawayTracker(RunawayConfig())
    proc = lambda gb: [ProcRec(7, 1, int(T0 * NS), "Python", int(gb * GIB), 42)]  # noqa: E731
    news = []
    for i, gb in enumerate([0.5, 2, 6, 20, 60, 68, 40]):
        rows, new = tr.observe(ts(T0 + 10 * i), T0 + 10 * i, 1, proc(gb), set())
        news += new
    assert len(news) == 1 and news[0]["kind"] == "spike"
    row = rows[0]
    assert row["peak_footprint_u64"] == 68 * GIB and row["last_footprint_u64"] == 40 * GIB
    assert row["start_footprint_u64"] == 2 * GIB, "tracking starts at track_min_gb"
    assert row["is_pytest"] == 0 and row["source"] == "live"


def test_idle_then_jump_is_still_a_spike():
    """Process age does not matter: an hour at 2 GB, then a jump within a minute."""
    tr = RunawayTracker(RunawayConfig())
    proc = lambda gb: [ProcRec(7, 1, int((T0 - 7200) * NS), "Python", int(gb * GIB))]  # noqa: E731
    rows = []
    for i in range(0, 3600, 60):
        rows, _ = tr.observe(ts(T0 + i), T0 + i, 1, proc(2.0), set())
    assert rows == []
    rows, new = tr.observe(ts(T0 + 3630), T0 + 3630, 1, proc(60), set())
    assert new and new[0]["kind"] == "spike"


def test_slow_pytest_growth_is_a_leak_with_label():
    calls = []

    def label_fn(root_pid, by_pid):
        calls.append(root_pid)
        assert by_pid[root_pid].name == "Python"
        return "duxre/dash-agents-8", "abc123"

    tr = RunawayTracker(RunawayConfig(), label_fn=label_fn)
    flagged = None
    for minute in range(0, 31):
        size = 1.5 + minute * 0.3  # ~0.3 GiB/min, like the tests/unit leak
        _rows, new = tr.observe(
            ts(T0 + 60 * minute),
            T0 + 60 * minute,
            1,
            pytest_tree(size / 3, size / 3, size / 3),
            {30},
        )
        if new:
            flagged = (minute, new[0])
    assert flagged is not None
    minute, row = flagged
    assert minute == 20, "leak needs leak_age_min of tracking"
    assert row["kind"] == "leak" and row["is_pytest"] == 1 and row["max_procs"] == 3
    assert row["label"] == "duxre/dash-agents-8" and row["cwd_hash"] == "abc123"
    assert calls == [30], "label resolved once, at flag time"


def test_big_fast_short_lived_climb_below_spike_gb_is_a_spike():
    # The 2026-11-09 grep: ~0.8 GB/min from 1.2 to 13.3 GB, gone after 16 minutes - below
    # spike_gb (16) and younger than leak_age_min (20), so neither older rule flagged it.
    tr = RunawayTracker(RunawayConfig())
    news = []
    for minute in range(16):
        gb = 1.2 + minute * 0.8
        _rows, new = tr.observe(
            ts(T0 + 60 * minute),
            T0 + 60 * minute,
            1,
            [ProcRec(7, 1, int(T0 * NS), "grep", int(gb * GIB))],
            set(),
        )
        news += new
    assert len(news) == 1 and news[0]["kind"] == "spike"
    assert news[0]["flagged_ts"] == ts(T0 + 60 * 9), "flagged on first reaching fast_gb (8 GB)"


def test_fast_rule_needs_both_size_and_speed():
    for step_gb, minutes in [(0.6, 20), (0.9, 8)]:  # 8+ GB but slower; fast but under 8 GB
        tr = RunawayTracker(RunawayConfig(leak_age_min=1000))
        news = []
        for minute in range(minutes):
            proc = [ProcRec(7, 1, int(T0 * NS), "grep", int((1.2 + minute * step_gb) * GIB))]
            news += tr.observe(ts(T0 + 60 * minute), T0 + 60 * minute, 1, proc, set())[1]
        assert news == [], (step_gb, minutes)


def test_slow_climb_past_spike_threshold_stays_a_leak():
    tr = RunawayTracker(RunawayConfig())
    rows = []
    for minute in range(0, 60):
        gb = 2 + minute * 0.5
        rows, _ = tr.observe(
            ts(T0 + 60 * minute),
            T0 + 60 * minute,
            1,
            [ProcRec(7, 1, int(T0 * NS), "Python", int(gb * GIB))],
            set(),
        )
    assert rows[0]["kind"] == "leak" and rows[0]["peak_footprint_u64"] > 16 * GIB


def test_leak_upgrades_to_spike_on_a_sudden_jump():
    tr = RunawayTracker(RunawayConfig())
    p = lambda gb: [ProcRec(7, 1, int(T0 * NS), "Python", int(gb * GIB))]  # noqa: E731
    for minute in range(0, 21):
        rows, _ = tr.observe(ts(T0 + 60 * minute), T0 + 60 * minute, 1, p(1 + minute * 0.2), None)
    assert rows[0]["kind"] == "leak"
    rows, new = tr.observe(ts(T0 + 1290), T0 + 1290, 1, p(63), None)
    assert rows[0]["kind"] == "spike" and new == [], "upgrade is not a new flag"
    assert rows[0]["is_pytest"] is None, "unknown without pytest information"


def test_small_groups_are_ignored_and_ended_groups_expire():
    tr = RunawayTracker(RunawayConfig())
    small = [ProcRec(7, 1, int(T0 * NS), "Python", int(0.5 * GIB))]
    assert tr.observe(ts(T0), T0, 1, small, set()) == ([], [])
    assert tr.groups == {}
    big = [ProcRec(8, 1, int(T0 * NS), "Python", 20 * GIB)]
    tr.observe(ts(T0), T0, 1, big, set())
    assert len(tr.groups) == 1
    tr.observe(ts(T0 + 60), T0 + 60, 1, [], set())
    assert len(tr.groups) == 1, "a missing sample is not an ending"
    tr.observe(ts(T0 + ABSENT_EXPIRE_S + 61), T0 + ABSENT_EXPIRE_S + 61, 1, [], set())
    assert tr.groups == {}


def test_describe_cwd_keeps_only_two_components(tmp_path):
    home = "/Users/someone"
    assert describe_cwd(f"{home}/_code/duxre/dash-agents-8", home) == "duxre/dash-agents-8"
    assert describe_cwd(f"{home}/x", home) == "x"
    assert describe_cwd("/private/tmp/a/b/c", home) == "b/c"
    assert describe_cwd(None, home) is None


def test_upsert_merges_across_collector_restarts(store):
    base = {
        "boot_id": 1,
        "root_pid": 7,
        "root_ctime_ns": 123,
        "name": "Python",
        "is_pytest": None,
        "label": None,
        "cwd_hash": None,
        "max_threads": 4,
        "source": "live",
    }
    first = {
        **base,
        "kind": "leak",
        "first_seen_ts": ts(T0),
        "flagged_ts": ts(T0 + 1200),
        "peak_ts": ts(T0 + 1300),
        "last_seen_ts": ts(T0 + 1300),
        "start_footprint_u64": 1 * GIB,
        "peak_footprint_u64": 10 * GIB,
        "last_footprint_u64": 10 * GIB,
        "max_procs": 3,
    }
    # After a restart the new tracker starts late, smaller history, but sees a bigger peak.
    second = {
        **base,
        "kind": "spike",
        "is_pytest": 1,
        "label": "duxre/dash-agents-8",
        "first_seen_ts": ts(T0 + 1400),
        "flagged_ts": ts(T0 + 1400),
        "peak_ts": ts(T0 + 1450),
        "last_seen_ts": ts(T0 + 1500),
        "start_footprint_u64": 9 * GIB,
        "peak_footprint_u64": 40 * GIB,
        "last_footprint_u64": 30 * GIB,
        "max_procs": 2,
    }
    store.upsert_runaways([first])
    store.upsert_runaways([second])
    r = dict(store.conn.execute("SELECT * FROM runaway").fetchone())
    assert store.conn.execute("SELECT COUNT(*) FROM runaway").fetchone()[0] == 1
    assert r["first_seen_ts"] == ts(T0) and r["start_footprint_u64"] == 1 * GIB
    assert r["flagged_ts"] == ts(T0 + 1200)
    assert r["peak_footprint_u64"] == 40 * GIB and r["peak_ts"] == ts(T0 + 1450)
    assert r["last_seen_ts"] == ts(T0 + 1500) and r["last_footprint_u64"] == 30 * GIB
    assert r["max_procs"] == 3 and r["is_pytest"] == 1
    assert r["label"] == "duxre/dash-agents-8"
    assert r["kind"] == "spike", "spike is sticky; a later leak verdict never downgrades it"
    store.upsert_runaways([{**second, "kind": "leak"}])
    assert store.conn.execute("SELECT kind FROM runaway").fetchone()[0] == "spike"
