"""Collector behaviour when the machine is swapping hard (the 2026-12-05 freeze).

That night one process walk took 202 s and the next never finished, so the host samples of the
final 18 minutes were never written; and a root process whose memory sat in swap was never
measured because ``top`` only ran for daemons with a large RSS.
"""

from __future__ import annotations

import json

from agentprof import config
from agentprof.collector import Collector


def _collector(**collect) -> Collector:
    cfg = config.load()
    cfg.collect.docker_enabled = False
    cfg.collect.proc_interval_s = 0
    cfg.collect.system_interval_s = 0
    for k, v in collect.items():
        setattr(cfg.collect, k, v)
    c = Collector(cfg)
    c.open()
    c.sysprocs.run_ps = lambda: "  104     1     0 1024 03:18 /System/smalld\n"
    return c


def _logs(c: Collector, component: str) -> list[tuple[str, str, dict]]:
    assert c.store is not None
    return [
        (r[0], r[1], json.loads(r[2]) if r[2] else {})
        for r in c.store.conn.execute(
            "SELECT level, message, detail_json FROM collector_log WHERE component=? ORDER BY id",
            (component,),
        )
    ]


def _counting_clock():
    n = {"t": -1}

    def mono():
        n["t"] += 1
        return float(n["t"])

    return mono


def _last(c: Collector, sql: str):
    assert c.store is not None
    row = c.store.conn.execute(sql).fetchone()
    return tuple(row) if row is not None else None


def test_cut_short_walk_keeps_host_samples_and_marks_partial_data():
    c = _collector(proc_budget_s=4.5)  # the walk stops after ~4 processes of this machine
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    c.procs.mono_fn = _counting_clock()
    observed: list = []
    c._observe_runaways = lambda *a, **kw: observed.append(1)
    try:
        for _ in range(3):
            c.cycle()
        n_host = _last(c, "SELECT count(*) FROM host_sample")[0]
        assert n_host == 3, "each cycle commits its host sample despite the cut walk"
        assert _last(c, "SELECT pytest_runs, pytest_workers FROM host_sample ORDER BY id DESC") == (
            None,
            None,
        ), "a partial process list gives absent pytest counts, not an undercount"
        marks = c.store.conn.execute(  # type: ignore[union-attr]
            "SELECT procs_truncated FROM collection_coverage ORDER BY rowid"
        ).fetchall()
        assert [m[0] for m in marks] == ["walk"] * 3
        assert observed == [], "runaway tracking skips cycles with a partial process list"
        warns = _logs(c, "procs")
        assert [m for _, m, _ in warns] == ["process walk cut short at its time budget"]
        assert warns[0][2]["count"] == 1 and warns[0][2]["phase"] == "walk"
        assert c.walks_truncated == 3
    finally:
        c.close()


def test_complete_walk_is_unmarked_and_tracks_runaways():
    c = _collector(proc_budget_s=0)
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    observed: list = []
    c._observe_runaways = lambda *a, **kw: observed.append(1)
    try:
        c.cycle()
        assert _last(c, "SELECT procs_truncated FROM collection_coverage") == (None,)
        assert _last(c, "SELECT pytest_runs FROM host_sample")[0] is not None
        assert observed == [1]
    finally:
        c.close()


def test_memory_pressure_reaches_the_system_sampler():
    c = _collector()
    started: list = []
    c.sysprocs.start_top = lambda: started.append(1) or (_ for _ in ()).throw(OSError("x"))
    real_sample = c.host.sample
    level = {"v": 1}

    def host_sample(*a, **kw):
        row = real_sample(*a, **kw)
        row["os_pressure_level"] = level["v"]
        return row

    c.host.sample = host_sample
    try:
        c.cycle()
        assert started == [], "normal pressure and small daemons: no top"
        level["v"] = 2
        c.cycle()
        assert started == [1], "pressure warning escalates to top"
    finally:
        c.close()


def test_host_sample_is_committed_before_the_process_walk():
    import sqlite3

    from agentprof import paths

    c = _collector()
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    real_sample = c.procs.sample
    visible: list = []

    def sample_and_peek(*a, **kw):
        # Another connection sees only committed data: the host row must already be there.
        other = sqlite3.connect(paths.db_path())
        try:
            visible.append(other.execute("SELECT count(*) FROM host_sample").fetchone()[0])
        finally:
            other.close()
        return real_sample(*a, **kw)

    c.procs.sample = sample_and_peek
    try:
        c.cycle()
        assert visible == [1]
    finally:
        c.close()


def test_host_sample_and_gaps_survive_a_failed_rest_of_cycle():
    c = _collector()
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    assert c.store is not None
    real_set = c.store.set_host_pytest
    set_calls: list = []

    def set_and_count(*a):
        set_calls.append(a)
        real_set(*a)

    def boom(_rows):
        raise RuntimeError("disk full")

    c.store.set_host_pytest = set_and_count
    c.store.insert_process_samples = boom
    gap = {"kind": "gap", "cause": "missed_cycles", "gap_s": 200.0}
    c.drift.check = lambda _pair: [gap]
    try:
        c.cycle()
        assert _last(c, "SELECT count(*) FROM host_sample") == (1,)
        assert set_calls, "the pytest counts were written ..."
        assert _last(c, "SELECT pytest_runs FROM host_sample") == (None,), "... then rolled back"
        cov = _last(c, "SELECT gaps_json, cycle_ms FROM collection_coverage")
        assert cov is not None and json.loads(cov[0]) == [gap], "the gap is kept for reports"
        assert cov[1] is None, "cycle_ms NULL marks a cycle that did not finish"
        assert "sampling gap" in [m for _, m, _ in _logs(c, "service")]
        assert [m for _, m, _ in _logs(c, "service")][-1] == "cycle failed"
        assert c.last_sample_utc is not None
    finally:
        c.close()


def test_walk_runs_without_holding_the_write_lock():
    import sqlite3

    from agentprof import paths

    c = _collector()
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    real_sample = c.procs.sample
    wrote: list = []

    def sample_and_write(*a, **kw):
        other = sqlite3.connect(paths.db_path(), timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")  # fails at once if the collector held the lock
            other.execute("ROLLBACK")
            wrote.append(True)
        finally:
            other.close()
        return real_sample(*a, **kw)

    c.procs.sample = sample_and_write
    try:
        c.cycle()
        assert wrote == [True]
        assert _last(c, "SELECT cycle_ms IS NOT NULL FROM collection_coverage") == (1,)
    finally:
        c.close()


def test_failed_host_sample_skips_sampling_but_not_housekeeping():
    c = _collector()
    walked: list = []
    scanned: list = []
    pruned: list = []
    c.procs.sample = lambda *a, **kw: walked.append(1)
    real_scan = c.ingester.scan
    c.ingester.scan = lambda: scanned.append(1) or real_scan()
    c._maybe_prune = lambda mono_ns: pruned.append(mono_ns)

    def boom(*_a, **_kw):
        raise OSError("sysctl failed")

    c.host.sample = boom
    try:
        c.cycle()
        assert _last(c, "SELECT count(*) FROM host_sample") == (0,)
        assert _last(c, "SELECT count(*) FROM collection_coverage") == (0,)
        assert walked == [], "no host row (and no boot id): no walk, no transaction 2"
        assert scanned == [1] and len(pruned) == 1, "ingest and prune still run"
        assert "host sample failed" in [m for _, m, _ in _logs(c, "service")]
        assert c.last_sample_utc is None
    finally:
        c.close()


def test_a_metric_that_failed_once_is_logged_once():
    c = _collector()
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    real_run = c.host._run
    calls = {"n": 0}

    def run(cmd):
        if cmd == ["sysctl", "vm.swapusage"]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("sysctl timed out")
        return real_run(cmd)

    c.host._run = run
    try:
        for _ in range(4):
            c.cycle()
        warns = [d for _, m, d in _logs(c, "host") if m == "metric unavailable"]
        assert warns == [{"metric": "swapusage", "count": 1}]
    finally:
        c.close()
