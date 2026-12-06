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


def test_cut_short_walk_still_writes_the_host_sample_and_logs_once():
    c = _collector(proc_budget_s=5.0)
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    ticks = iter(range(1_000_000))
    c.procs.mono_fn = lambda: float(next(ticks)) * 100.0  # every clock read is 100 s later
    try:
        for _ in range(3):
            c.cycle()
        assert c.store is not None
        n_host = c.store.conn.execute("SELECT count(*) FROM host_sample").fetchone()[0]
        assert n_host == 3, "each cycle commits its host sample despite the slow walk"
        warns = _logs(c, "procs")
        assert [m for _, m, _ in warns] == ["process walk cut short at its time budget"]
        assert warns[0][2]["count"] == 1 and warns[0][2]["budget_s"] == 5.0
        assert c.walks_truncated == 3, "counted every time, logged at 1, 10, 100, ..."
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
