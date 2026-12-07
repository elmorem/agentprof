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
