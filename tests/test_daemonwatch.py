"""Daemon warning lines: crossing, re-notify on growth, clearing, restarts, config, status."""

from __future__ import annotations

from agentprof import cli
from agentprof.config import WatchConfig, load
from agentprof.sampler.daemonwatch import DaemonWatch
from agentprof.sampler.procs import ProcRecord

GIB = 1024**3
C0 = 1_700_000_000 * 1_000_000_000


def fsev(gb: float, pid: int = 104, ctime: int = C0, name: str = "fseventsd") -> ProcRecord:
    return ProcRecord(pid, 1, ctime, name, int(gb * GIB))


def make(**kw) -> tuple[DaemonWatch, list[tuple[str, str]]]:
    sent: list[tuple[str, str]] = []
    cfg = WatchConfig(**kw)
    return DaemonWatch(cfg, notify_fn=lambda t, m: sent.append((t, m))), sent


def kinds(events: list[dict]) -> list[str]:
    return [e["kind"] for e in events]


def test_below_line_is_quiet():
    w, sent = make()
    assert w.observe("t1", [fsev(2.9)]) == []
    assert sent == []
    snap = w.snapshot()["fseventsd"]
    assert snap["seen"] and not snap["over"] and snap["gb"] == 2.9


def test_crossing_warns_once_then_renotifies_per_step():
    w, sent = make()  # line 3 GB, step 2 GB
    assert kinds(w.observe("t1", [fsev(3.2)])) == ["warn"]
    assert kinds(w.observe("t2", [fsev(4.5)])) == []  # +1.3 GB < step
    assert kinds(w.observe("t3", [fsev(5.3)])) == ["worse"]  # +2.1 GB since last alert
    assert kinds(w.observe("t4", [fsev(6.0)])) == []
    assert len(sent) == 2
    assert "3.2 GB" in sent[0][0] and "killall fseventsd" in sent[0][1]
    snap = w.snapshot()["fseventsd"]
    assert snap["over"] and snap["since_utc"] == "t1"


def test_clears_below_ratio_not_just_below_line():
    w, sent = make()
    w.observe("t1", [fsev(3.5)])
    assert kinds(w.observe("t2", [fsev(2.5)])) == []  # 2.5 >= 0.8 * 3: still over
    ev = w.observe("t3", [fsev(2.3)])
    assert kinds(ev) == ["clear"]
    assert len(sent) == 1  # clearing is logged, not notified
    assert not w.snapshot()["fseventsd"]["over"]
    assert kinds(w.observe("t4", [fsev(3.1)])) == ["warn"]  # can warn again


def test_absent_from_sample_clears_and_forgets():
    w, _ = make()
    w.observe("t1", [fsev(4.0)])
    assert kinds(w.observe("t2", [])) == ["clear"]
    assert w.snapshot()["fseventsd"] == {"seen": False, "warn_gb": 3.0}
    assert w.observe("t3", []) == []


def test_restarted_daemon_is_a_new_identity():
    w, _ = make()
    w.observe("t1", [fsev(7.5)])
    ev = w.observe("t2", [fsev(3.4, ctime=C0 + 10**12)])  # same pid, new start time
    assert sorted(kinds(ev)) == ["clear", "warn"]


def test_unwatched_and_unsized_processes_are_ignored():
    w, sent = make()
    assert (
        w.observe("t1", [fsev(50, name="mds_stores"), ProcRecord(104, 1, C0, "fseventsd", None)])
        == []
    )
    assert sent == []


def test_notify_off_still_reports_events():
    w, sent = make(notify=False)
    assert kinds(w.observe("t1", [fsev(9)])) == ["warn"]
    assert sent == []


def test_notifier_failure_never_raises():
    def boom(_t, _m):
        raise OSError("no osascript")

    w = DaemonWatch(WatchConfig(), notify_fn=boom)
    assert kinds(w.observe("t1", [fsev(9)])) == ["warn"]


def test_config_replaces_daemon_map(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[watch]\ndaemons = { mds_stores = 6 }\nnotify = false\n")
    cfg = load(p)
    assert cfg.watch.daemons == {"mds_stores": 6}
    assert cfg.watch.notify is False
    assert load(tmp_path / "missing.toml").watch.daemons == {"fseventsd": 3.0}


def test_status_lines():
    lines = cli._watch_lines(
        {
            "fseventsd": {
                "seen": True,
                "pid": 104,
                "gb": 7.46,
                "warn_gb": 3.0,
                "over": True,
                "since_utc": "t1",
            },
            "mds_stores": {"seen": False, "warn_gb": 6.0},
        }
    )
    assert "OVER" in lines[0] and "fseventsd 7.46 GB" in lines[0]
    assert lines[1] == "  watch: mds_stores small (warning at 6.0 GB)"
