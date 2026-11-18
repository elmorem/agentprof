"""Daemon warning lines: crossing, re-notify, clearing, restarts, rollback, config, collector."""

from __future__ import annotations

import json

from agentprof import cli, config, paths
from agentprof.collector import Collector
from agentprof.config import WatchConfig, load
from agentprof.sampler import sysprocs as sp
from agentprof.sampler.daemonwatch import DaemonWatch
from agentprof.sampler.procs import ProcRecord

GIB = 1024**3
C0 = 1_700_000_000 * 1_000_000_000


def fsev(gb: float, pid: int = 104, ctime: int = C0, name: str = "fseventsd") -> ProcRecord:
    return ProcRecord(pid, 1, ctime, name, int(gb * GIB))


def kinds(events: list[dict]) -> list[str]:
    return [e["kind"] for e in events]


# ------------------------------------------------------------------------------ state machine
def test_below_line_is_quiet():
    w = DaemonWatch(WatchConfig())
    assert w.observe("t1", [fsev(2.9)]) == []
    snap = w.snapshot()["fseventsd"]
    assert snap["seen"] and not snap["over"] and snap["gb"] == 2.9


def test_crossing_warns_once_then_renotifies_per_step():
    w = DaemonWatch(WatchConfig())  # line 3 GB, step 2 GB
    ev = w.observe("t1", [fsev(3.2)])
    assert kinds(ev) == ["warn"]
    assert ev[0]["log_message"] == "daemon over warning line"  # fixed: sizes live in detail
    assert "3.2 GB" in ev[0]["title"] and "killall fseventsd" in ev[0]["message"]
    assert kinds(w.observe("t2", [fsev(4.5)])) == []  # +1.3 GB < step
    assert kinds(w.observe("t3", [fsev(5.3)])) == ["worse"]  # +2.1 GB since last alert
    assert kinds(w.observe("t4", [fsev(6.0)])) == []
    snap = w.snapshot()["fseventsd"]
    assert snap["over"] and snap["since_utc"] == "t1"


def test_clears_below_ratio_not_just_below_line():
    w = DaemonWatch(WatchConfig())
    w.observe("t1", [fsev(3.5)])
    assert kinds(w.observe("t2", [fsev(2.5)])) == []  # 2.5 >= 0.8 * 3: still over
    assert kinds(w.observe("t3", [fsev(2.3)])) == ["clear"]
    assert not w.snapshot()["fseventsd"]["over"]
    assert kinds(w.observe("t4", [fsev(3.1)])) == ["warn"]  # can warn again


def test_absent_from_sample_clears_and_forgets():
    w = DaemonWatch(WatchConfig(), floor_mb=200)
    w.observe("t1", [fsev(4.0)])
    assert kinds(w.observe("t2", [])) == ["clear"]
    assert w.snapshot()["fseventsd"] == {"seen": False, "warn_gb": 3.0, "floor_gb": 0.2}
    assert w.observe("t3", []) == []


def test_restarted_daemon_is_a_new_identity():
    w = DaemonWatch(WatchConfig())
    w.observe("t1", [fsev(7.5)])
    ev = w.observe("t2", [fsev(3.4, ctime=C0 + 10**12)])  # same pid, new start time
    assert sorted(kinds(ev)) == ["clear", "warn"]


def test_unwatched_and_unsized_processes_are_ignored():
    w = DaemonWatch(WatchConfig())
    recs = [fsev(50, name="mds_stores"), ProcRecord(104, 1, C0, "fseventsd", None)]
    assert w.observe("t1", recs) == []


def test_rollback_reports_the_crossing_again():
    w = DaemonWatch(WatchConfig())
    assert kinds(w.observe("t1", [fsev(4)])) == ["warn"]
    w.rollback()  # the cycle that would have stored the warning failed
    assert kinds(w.observe("t2", [fsev(4)])) == ["warn"]
    w.commit()
    w.rollback()  # nothing pending: a committed warning is not undone
    assert w.observe("t3", [fsev(4)]) == []


def test_hand_built_bad_values_cannot_flap_or_spam():
    w = DaemonWatch(WatchConfig(renotify_step_gb=0, clear_ratio=1.5))
    w.observe("t1", [fsev(3.0)])
    assert w.observe("t2", [fsev(3.0)]) == []  # ratio fell back to 0.8: no clear
    assert w.observe("t3", [fsev(3.1)]) == []  # step floor 0.25 GB: no "worse" spam


def test_escalate_bytes_is_a_quarter_of_each_line():
    assert DaemonWatch(WatchConfig()).escalate_bytes() == {"fseventsd": int(0.75 * GIB)}


# ------------------------------------------------------------------------------------ config
def test_config_replaces_daemon_map(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("[watch]\ndaemons = { mds_stores = 6 }\nnotify = false\n")
    cfg = load(p)
    assert cfg.watch.daemons == {"mds_stores": 6.0}
    assert cfg.watch.notify is False
    assert load(tmp_path / "missing.toml").watch.daemons == {"fseventsd": 3.0}


def test_config_typos_fall_back_instead_of_crashing(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '[watch]\ndaemons = { fseventsd = "3", mds = true, ok = 2, neg = -1 }\n'
        'renotify_step_gb = "x"\nclear_ratio = 2\n'
    )
    w = load(p).watch
    assert w.daemons == {"ok": 2.0}
    assert (w.renotify_step_gb, w.clear_ratio) == (2.0, 0.8)
    p.write_text('[watch]\ndaemons = "fseventsd"\n')
    assert load(p).watch.daemons == {"fseventsd": 3.0}


# ------------------------------------------------------------------------------- sampler hook
def test_watched_name_triggers_footprint_read_below_global_escalation():
    started = []

    def start_top():
        started.append(1)
        raise OSError("no top in tests")

    s = sp.SystemProcessSampler(
        uid=501,
        escalate_gb=10,
        escalate_names={"fseventsd": int(0.75 * GIB)},
        run_ps=lambda: "  129     1     0 1048576 03:18 /System/fseventsd",  # 1 GiB RSS
        start_top=start_top,
    )
    s.sample("t", 0, 1_800_000_000.0, "h", 1)
    assert started == [1]


# ------------------------------------------------------------------------------------ collector
def _collector(ps_gb: list) -> tuple[Collector, list]:
    """A collector whose ps reports fseventsd at successive sizes (None = ps fails)."""
    cfg = config.load()
    cfg.collect.docker_enabled = False
    cfg.collect.system_interval_s = 0  # sample root processes every cycle
    cfg.collect.proc_interval_s = 0  # ... which only happens on process-sampling cycles
    c = Collector(cfg)
    c.open()
    sent: list = []
    c.notify_fn = lambda t, m: sent.append((t, m))
    sizes = iter(ps_gb)

    def run_ps():
        gb = next(sizes)
        if gb is None:
            raise TimeoutError("ps timed out")
        return f"  104     1     0 {int(gb * GIB / 1024)} 03:18 /System/fseventsd"

    c.sysprocs.run_ps = run_ps
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    return c, sent


def _watch_rows(c: Collector) -> list[tuple[str, str, dict]]:
    assert c.store is not None
    return [
        (r[0], r[1], json.loads(r[2]))
        for r in c.store.conn.execute(
            "SELECT level, message, detail_json FROM collector_log WHERE component='watch' ORDER BY id"
        )
    ]


def test_collector_logs_notifies_and_reports_status():
    c, sent = _collector([4.0, 6.5, 1.0])
    try:
        c.cycle()
        rows = _watch_rows(c)
        assert [(lvl, msg) for lvl, msg, _ in rows] == [("warn", "daemon over warning line")]
        assert rows[0][2]["name"] == "fseventsd" and rows[0][2]["ctime_ns"]
        assert len(sent) == 1 and "fseventsd" in sent[0][0]
        status = json.loads(paths.status_file().read_text())
        assert status["watch"]["fseventsd"]["over"] is True
        c.cycle()  # +2.5 GB -> worse
        c.cycle()  # below the floor -> absent -> clear (not notified)
        assert [m for _, m, _ in _watch_rows(c)][1:] == [
            "daemon still growing over warning line",
            "daemon back below warning line",
        ]
        assert len(sent) == 2
    finally:
        c.close()


def test_failed_ps_does_not_clear_or_renotify():
    c, sent = _collector([4.0, None, 4.0])
    try:
        for _ in range(3):
            c.cycle()
        assert c.sysprocs.failures == 1  # the middle sample really failed
        assert [m for _, m, _ in _watch_rows(c)] == ["daemon over warning line"]
        assert len(sent) == 1
    finally:
        c.close()


def test_notifier_failure_is_counted_not_raised():
    c, _ = _collector([4.0])

    def boom(_t, _m):
        raise OSError("no osascript")

    c.notify_fn = boom
    try:
        c.cycle()
        assert c.selfmon.failures.get("notify") == 1
        assert len(_watch_rows(c)) == 1
    finally:
        c.close()


# ------------------------------------------------------------------------------------ status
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
            "mds_stores": {"seen": False, "warn_gb": 6.0, "floor_gb": 0.2},
        }
    )
    assert "OVER" in lines[0] and "fseventsd 7.46 GB" in lines[0]
    assert lines[1] == "  watch: mds_stores not seen above 0.2 GB (warning at 6.0 GB)"
