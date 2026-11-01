"""§I.7 Sleep/wake and clock changes."""

from __future__ import annotations

import json

from agentprof import clock, config
from agentprof.clock import ClockPair, DriftDetector
from agentprof.collector import Collector

S = 1_000_000_000


def pair(wall_s, mono_s, awake_s):
    return ClockPair(
        clock.format_utc(int(wall_s * S)), int(mono_s * S), int(wall_s * S), int(awake_s * S)
    )


def test_sleep_gap_detected():
    d = DriftDetector(interval_s=5)
    d.check(pair(1000, 100, 100))
    # Slept for one hour: continuous mono and wall advance, awake clock paused.
    events = d.check(pair(4605, 3705, 105))
    assert [e["kind"] for e in events] == ["gap"]
    assert events[0]["cause"] == "sleep" and events[0]["gap_s"] == 3605


def test_stall_is_missed_cycles():
    d = DriftDetector(interval_s=5)
    d.check(pair(1000, 100, 100))
    events = d.check(pair(1030, 130, 130))
    assert events[0]["cause"] == "missed_cycles"


def test_wall_jump_is_clock_adjustment_not_gap():
    d = DriftDetector(interval_s=5)
    d.check(pair(1000, 100, 100))
    events = d.check(pair(1000 + 3600 + 5, 105, 105))  # someone set the clock forward 1 h
    assert [e["kind"] for e in events] == ["clock_adjustment"]
    assert events[0]["drift_s"] == 3600


def test_ntp_small_step_records_adjustment_without_gap():
    d = DriftDetector(interval_s=5)
    d.check(pair(1000, 100, 100))
    events = d.check(pair(1008, 105, 105))  # 3 s step
    assert [e["kind"] for e in events] == ["clock_adjustment"]
    assert d.check(pair(1013, 110, 110)) == []


def test_collector_records_gap_without_interpolating(monkeypatch):
    seq = iter(
        [
            pair(1_800_000_000, 100, 100),
            pair(1_800_003_605, 3705, 105),
            pair(1_800_003_610, 3710, 110),
        ]
    )
    monkeypatch.setattr(clock.ClockPair, "now", classmethod(lambda cls: next(seq)))
    cfg = config.load()
    cfg.collect.docker_enabled = False
    col = Collector(cfg)
    col.open()
    try:
        for _ in range(3):
            col.cycle()
        c = col.store.conn
        assert c.execute("SELECT COUNT(*) FROM host_sample").fetchone()[0] == 3, "no fake samples"
        gaps = [
            json.loads(r[0])
            for r in c.execute(
                "SELECT gaps_json FROM collection_coverage WHERE gaps_json IS NOT NULL"
            )
        ]
        assert len(gaps) == 1 and gaps[0][0]["cause"] == "sleep"
        monos = [r[0] for r in c.execute("SELECT mono_ns FROM host_sample ORDER BY id")]
        assert monos == sorted(monos), "no negative durations"
    finally:
        col.close()
