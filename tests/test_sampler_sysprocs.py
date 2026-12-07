"""Other users' processes (root daemons) via ps, with top escalation for footprint."""

from __future__ import annotations

import sys

import pytest

from agentprof.config import RunawayConfig
from agentprof.sampler import sysprocs as sp
from agentprof.sampler.runaway import RunawayTracker

GIB = 1024**3
NOW = 1_800_000_000.0
NS = 1_000_000_000


def ps_text(fsevents_gb: float) -> str:
    kb = int(fsevents_gb * GIB / 1024)
    return "\n".join(
        [
            f"  129     1     0 {kb} 03:18 /System/Library/.../Support/fseventsd",
            "  172     1    88  115136 12-04:07:48 /System/Library/.../WindowServer",
            "  316     1   308  360960 12-04:07:47 /System/Library/.../mds_stores",
            "  555     1   501 3300000 2-01:00:00 /Applications/iTerm.app/Contents/MacOS/iTerm2",
            "  999     1     0      12 00:01 /usr/sbin/tiny",
            "garbage line",
        ]
    )


TOP_TEXT = """Processes: 900 total
PhysMem: 63G used (5G wired), 1G unused.

PID    UID MEM
129    0   19G
172    88  791M
555    501 3257M+
"""


class FakeTop:
    def __init__(self, text=TOP_TEXT, done=True):
        self.text, self.done = text, done

    def poll(self):
        return 0 if self.done else None

    def communicate(self, timeout=None):
        return self.text, ""


def test_parsers():
    assert sp.parse_etime("03:18") == 198
    assert sp.parse_etime("1:00:00") == 3600
    assert sp.parse_etime("12-04:07:48") == ((12 * 24 + 4) * 60 + 7) * 60 + 48
    assert sp.parse_etime("x") is None
    assert sp.parse_mem("19G") == 19 * GIB and sp.parse_mem("8070M+") == 8070 * 1024**2
    assert sp.parse_mem("?") is None
    assert sp.parse_top(TOP_TEXT) == {129: 19 * GIB, 172: 791 * 1024**2, 555: 3257 * 1024**2}
    procs = sp.parse_ps(ps_text(4), NOW, skip_uid=501)
    assert [p.pid for p in procs] == [129, 172, 316, 999], "own processes are skipped"
    fse = procs[0]
    assert fse.name == "fseventsd" and fse.uid == 0 and fse.ctime_ns == round(NOW - 198) * NS


def test_escalates_to_top_once_and_attaches_footprint():
    started = []
    s = sp.SystemProcessSampler(
        uid=501,
        run_ps=lambda: ps_text(4),
        start_top=lambda: started.append(1) or FakeTop(done=False),
    )
    rows, recs = s.sample("t1", 0, NOW, "h", 1)
    assert started == [1], "a root process above 1 GB resident triggers top"
    r = {x["name"]: x for x in rows}
    assert set(r) == {"fseventsd", "mds_stores"}, "below 200 MB (WindowServer by rss) not stored"
    assert r["fseventsd"]["phys_footprint_u64"] is None and r["fseventsd"]["pgid"] == -1
    assert r["fseventsd"]["rss_u64"] == 4 * GIB

    s.top_proc = FakeTop()  # top has finished meanwhile
    rows, recs = s.sample("t2", 15 * NS, NOW + 15, "h", 1)
    assert started == [1], "not restarted within top_min_interval_s"
    r = {x["name"]: x for x in rows}
    assert r["fseventsd"]["phys_footprint_u64"] == 19 * GIB
    assert r["WindowServer"]["phys_footprint_u64"] == 791 * 1024**2
    rec = {x.name: x for x in recs}["fseventsd"]
    assert rec.footprint == 19 * GIB, "runaway detection sees the larger of rss and footprint"

    s.sample("t3", 130 * NS, NOW + 130, "h", 1)
    assert started == [1, 1], "escalation repeats after the minimum interval"


def test_no_escalation_when_daemons_are_small():
    started = []
    s = sp.SystemProcessSampler(
        uid=501, run_ps=lambda: ps_text(0.3), start_top=lambda: started.append(1)
    )
    s.sample("t", 0, NOW, "h", 1)
    assert started == []


def test_footprint_dropped_when_pid_is_reused():
    s = sp.SystemProcessSampler(uid=501, run_ps=lambda: ps_text(4), start_top=FakeTop)
    s.sample("t1", 0, NOW, "h", 1)
    s.sample("t2", 15 * NS, NOW + 15, "h", 1)
    assert 129 in s.footprints
    # fseventsd restarted: same pid 129 but a new start time.
    s.run_ps = lambda: ps_text(0.01).replace("03:18", "00:05")
    s.sample("t3", 30 * NS, NOW + 30, "h", 1)
    assert 129 not in s.footprints


def test_start_time_jitter_keeps_one_process_identity():
    # ps elapsed time is whole seconds: at NOW+0.6 with 198 s elapsed the derived start rounds to
    # NOW-197, at NOW+15.4 with 213 s elapsed to NOW-198 - the same fseventsd both times.
    s = sp.SystemProcessSampler(uid=501, run_ps=lambda: ps_text(4), start_top=FakeTop)
    assert round(NOW + 0.6 - 198) != round(NOW + 15.4 - 213), "the raw values do differ"
    _rows, first = s.sample("t1", 0, NOW + 0.6, "h", 1)
    s.run_ps = lambda: ps_text(4).replace("03:18", "03:33")
    rows, second = s.sample("t2", 15 * NS, NOW + 15.4, "h", 1)
    fse1 = {r.name: r for r in first}["fseventsd"]
    fse2 = {r.name: r for r in second}["fseventsd"]
    assert fse1.ctime_ns == fse2.ctime_ns, "one identity for runaway tracking"
    assert {r["name"]: r for r in rows}["fseventsd"]["ctime_mono_ns"] == fse1.ctime_ns
    assert s.footprints[129][1] == 19 * GIB
    s.run_ps = lambda: ps_text(4).replace("03:18", "03:49")  # NOW+30.4-229 rounds to NOW-199
    s.sample("t3", 30 * NS, NOW + 30.4, "h", 1)
    assert s.footprints[129][1] == 19 * GIB, "top's footprint is kept, not dropped as a new pid"


def test_ps_failure_is_counted_not_raised():
    def boom():
        raise OSError("no ps")

    s = sp.SystemProcessSampler(uid=501, run_ps=boom)
    assert s.sample("t", 0, NOW, "h", 1) == ([], [])
    assert s.failures == 1


def test_a_ballooning_root_daemon_is_flagged_as_a_runaway():
    tr = RunawayTracker(RunawayConfig())
    s = sp.SystemProcessSampler(uid=501, start_top=lambda: FakeTop(done=False))
    new_all = []
    for i, gb in enumerate([0.5, 2, 6, 12, 19]):
        s.run_ps = lambda gb=gb: ps_text(gb)
        _rows, recs = s.sample(f"t{i}", i * 15 * NS, NOW + 15 * i, "h", 1)
        from agentprof import clock

        ts = clock.format_utc(int((NOW + 15 * i) * NS))
        _r, new = tr.observe(ts, NOW + 15 * i, 1, recs, set())
        new_all += new
    assert len(new_all) == 1
    assert new_all[0]["name"] == "fseventsd" and new_all[0]["kind"] == "spike"
    assert new_all[0]["peak_footprint_u64"] >= 19 * GIB - 1024


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ps")
def test_real_ps_sees_root_processes():
    s = sp.SystemProcessSampler(min_store_mb=1, escalate_gb=10_000)
    import time

    rows, _recs = s.sample("t", 0, time.time(), "h", 1)
    names = {r["name"] for r in rows}
    assert "launchd" in names or "WindowServer" in names or "logd" in names


def test_memory_pressure_escalates_to_top_even_when_daemons_look_small():
    # A root daemon whose memory is compressed or swapped out has a small RSS; on 2026-12-05
    # ~55 GB went unattributed because ps alone never triggered a footprint read.
    started = []
    s = sp.SystemProcessSampler(
        uid=501, run_ps=lambda: ps_text(0.3), start_top=lambda: started.append(1) or FakeTop()
    )
    s.sample("t1", 0, NOW, "h", 1, pressure=False)
    assert started == []
    s.sample("t2", 15 * NS, NOW + 15, "h", 1, pressure=True)
    assert started == [1]
    rows, _recs = s.sample("t3", 30 * NS, NOW + 30, "h", 1, pressure=True)
    assert started == [1], "still rate-limited by top_min_interval_s"
    r = {x["name"]: x for x in rows}
    assert r["fseventsd"]["phys_footprint_u64"] == 19 * GIB, "top's footprint is attached"
