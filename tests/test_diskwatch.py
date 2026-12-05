"""Disk free-space lines: levels, hysteresis, rollback, config, collector wiring, status."""

from __future__ import annotations

import json
import time

from agentprof import cleanup_ipc, cli, config, paths
from agentprof.collector import Collector
from agentprof.config import DiskConfig, load
from agentprof.sampler.diskwatch import DiskReading, DiskWatch, read_disk

GIB = 1024**3
TOTAL = 926 * GIB


def r(gb: float) -> DiskReading:
    return DiskReading(int(gb * GIB), TOTAL)


def kinds(events: list[dict]) -> list[tuple[str, str]]:
    return [(e["kind"], e["level"]) for e in events]


# ------------------------------------------------------------------------------ state machine
def test_plenty_of_space_is_quiet():
    w = DiskWatch(DiskConfig())
    assert w.observe("t1", r(276)) == []
    snap = w.snapshot()
    assert snap["level"] == "ok" and snap["free_gb"] == 276.0 and snap["total_gb"] == 926.0


def test_each_line_down_is_one_worse_event():
    w = DiskWatch(DiskConfig())  # 100 / 50 / 20
    assert kinds(w.observe("t1", r(99))) == [("worse", "warn")]
    assert kinds(w.observe("t2", r(60))) == []
    assert kinds(w.observe("t3", r(49))) == [("worse", "clean")]
    assert kinds(w.observe("t4", r(6.7))) == [("worse", "urgent")]
    ev = w.snapshot()
    assert ev["level"] == "urgent" and ev["since_utc"] == "t1"  # since the first line crossed


def test_jumping_several_lines_reports_only_the_new_level():
    w = DiskWatch(DiskConfig())
    ev = w.observe("t1", r(7))
    assert kinds(ev) == [("worse", "urgent")]
    assert ev[0]["from_level"] == "ok" and ev[0]["log_message"] == "disk free space below a line"
    assert "almost full" in ev[0]["title"] and "7 GB" in ev[0]["title"]


def test_recovery_needs_the_margin_and_steps_down():
    w = DiskWatch(DiskConfig())  # margin 5 GB
    w.observe("t1", r(10))
    assert kinds(w.observe("t2", r(22))) == []  # above 20 but within the margin
    assert kinds(w.observe("t3", r(26))) == [("better", "clean")]
    assert kinds(w.observe("t4", r(131))) == [("clear", "ok")]  # several lines at once
    assert w.snapshot()["since_utc"] is None


def test_hovering_at_a_line_does_not_flap():
    w = DiskWatch(DiskConfig())
    out = []
    for i, gb in enumerate([99.5, 100.5, 99.8, 101, 99.9, 104]):
        out += w.observe(f"t{i}", r(gb))
    assert kinds(out) == [("worse", "warn")]


def test_rollback_reports_the_change_again():
    w = DiskWatch(DiskConfig())
    assert kinds(w.observe("t1", r(40))) == [("worse", "clean")]
    w.rollback()
    assert w.level == "ok" and w.last is None
    assert kinds(w.observe("t2", r(40))) == [("worse", "clean")]
    w.commit()
    w.rollback()  # nothing to undo after a commit
    assert w.level == "clean"


def test_messages_follow_auto_clean():
    on = DiskWatch(DiskConfig()).observe("t", r(40))[0]["message"]
    off = DiskWatch(DiskConfig(auto_clean=False)).observe("t", r(40))[0]["message"]
    assert "cleared automatically" in on and "agentprof cleanup" in off


def test_read_disk_reads_this_volume(tmp_path):
    d = read_disk(str(tmp_path))
    assert 0 < d.free_u64 <= d.total_u64


# ------------------------------------------------------------------------------------ config
def test_config_overrides_and_validation(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[disk]\nwarn_gb = 150\nclean_gb = 80\nurgent_gb = 30\nworktree_roots = ["~/x", 3]\n'
    )
    d = load(p).disk
    assert (d.warn_gb, d.clean_gb, d.urgent_gb) == (150.0, 80.0, 30.0)
    assert d.worktree_roots == ["~/x"]
    p.write_text('[disk]\nwarn_gb = 10\nclean_gb = 50\ncooldown_h = "x"\nauto_clean = "yes"\n')
    d = load(p).disk  # out of order -> all three lines back to defaults
    assert (d.warn_gb, d.clean_gb, d.urgent_gb) == (100.0, 50.0, 20.0)
    assert d.cooldown_h == 6.0 and d.auto_clean is True
    assert "[disk]" in config.DEFAULT_TOML


# ------------------------------------------------------------------------------------ collector
def _collector(free_gb: list[float]) -> tuple[Collector, list, list]:
    cfg = config.load()
    cfg.collect.docker_enabled = False
    c = Collector(cfg)
    c.open()
    sent: list = []
    launched: list = []
    c.disk_notify_fn = lambda t, m: sent.append((t, m))
    c.launch_cleanup = lambda level, run_id: launched.append(level)
    sizes = iter(free_gb)
    c.disk_reader = lambda _p: r(next(sizes))
    return c, sent, launched


def _cycle(c: Collector) -> None:
    c.next_disk_mono = 0  # due every cycle in tests
    c.cycle()


def _disk_msgs(c: Collector) -> list[str]:
    return [m for _, m, _ in _disk_rows(c)]


def _disk_rows(c: Collector) -> list[tuple[str, str, dict]]:
    assert c.store is not None
    return [
        (row[0], row[1], json.loads(row[2]) if row[2] else {})
        for row in c.store.conn.execute(
            "SELECT level, message, detail_json FROM collector_log WHERE component='disk' ORDER BY id"
        )
    ]


def test_collector_warns_launches_cleanup_and_reports_status():
    c, sent, launched = _collector([90, 45, 44, 12])
    try:
        _cycle(c)  # warn: notify, no cleanup
        assert _disk_msgs(c) == ["disk free space below a line"]
        assert len(sent) == 1 and launched == []
        status = json.loads(paths.status_file().read_text())
        assert status["disk"]["level"] == "warn" and status["disk"]["free_gb"] == 90.0
        assert status["disk"]["cleanup"]["running"] is False
        _cycle(c)  # clean: log "starting" inside the cycle, launch after commit
        assert launched == ["clean"] and _disk_msgs(c)[-1] == "cleanup starting"
        st = cleanup_ipc.load_state()
        assert st["last_level"] == "clean" and st["run_id"] and st["reported"] is False
        _cycle(c)  # still clean, inside the cooldown: nothing new
        assert launched == ["clean"] and len(sent) == 2
        _cycle(c)  # urgent: worse than the last run, so the cooldown is skipped
        assert launched == ["clean", "urgent"] and len(sent) == 3
    finally:
        c.close()


def test_cooldown_rules():
    now = time.time()
    st = {"last_start_epoch": now - 7 * 3600, "last_level": "clean"}
    d = DiskConfig()
    assert cleanup_ipc.should_launch(d, "clean", st, now)
    assert not cleanup_ipc.should_launch(d, "clean", {**st, "last_start_epoch": now}, now)
    assert cleanup_ipc.should_launch(d, "urgent", {**st, "last_start_epoch": now}, now)
    # a launch time far in the future (a clock that was wrong) does not block for years
    assert cleanup_ipc.should_launch(d, "clean", {**st, "last_start_epoch": now + 86400}, now)
    assert not cleanup_ipc.should_launch(DiskConfig(auto_clean=False), "urgent", {}, now)
    assert not cleanup_ipc.should_launch(d, "warn", {}, now)


def test_recovery_resets_the_cooldown():
    c, _sent, launched = _collector([40, 300, 40])
    try:
        _cycle(c)
        _cycle(c)  # back to ok: the next drop should not wait 6 h
        assert cleanup_ipc.load_state()["last_start_epoch"] is None
        _cycle(c)
        assert launched == ["clean", "clean"]
    finally:
        c.close()


def test_unwritable_state_does_not_relaunch_every_minute(monkeypatch):
    c, _sent, launched = _collector([40, 40, 40])
    monkeypatch.setattr(cleanup_ipc, "save_state", lambda state: False)
    try:
        for _ in range(3):
            _cycle(c)
        assert launched == ["clean"]  # the in-memory floor holds
    finally:
        c.close()


def test_running_cleanup_is_not_started_twice():
    c, _sent, launched = _collector([40])
    try:
        with cleanup_ipc.CleanupLock():
            _cycle(c)
            status = json.loads(paths.status_file().read_text())
        assert launched == [] and status["disk"]["cleanup"]["running"] is True
        assert "last_level" not in cleanup_ipc.load_state()  # not recorded, so it retries
    finally:
        c.close()


def test_inbox_summary_is_logged_once_and_marks_the_run_reported():
    c, _sent, _l = _collector([300, 300])
    try:
        cleanup_ipc.save_state(
            {"run_id": "1-2", "last_start_epoch": time.time(), "reported": False}
        )
        summary = {
            "id": "1-2",
            "level": "clean",
            "freed_u64": 3 * GIB,
            "free_after_u64": 300 * GIB,
            "steps": [
                {"name": "npm", "status": "done"},
                {"name": "nuget", "status": "skipped_busy"},
            ],
            "error": None,
        }
        f = cleanup_ipc.write_inbox(summary)
        assert f is not None and f.exists()
        _cycle(c)
        rows = [(lvl, d) for lvl, m, d in _disk_rows(c) if m == "cleanup finished"]
        assert rows == [
            (
                "info",
                {
                    "id": "1-2",
                    "level": "clean",
                    "started_utc": None,
                    "finished_utc": None,
                    "freed_u64": 3 * GIB,
                    "free_after_u64": 300 * GIB,
                    "steps": {"npm": "done", "nuget": "skipped_busy"},
                    "worktree_candidates": 0,
                    "error": None,
                },
            )
        ]
        assert not f.exists() and cleanup_ipc.load_state()["reported"] is True
        _cycle(c)
        assert _disk_msgs(c).count("cleanup finished") == 1
    finally:
        c.close()


def test_corrupt_inbox_files_never_stop_the_disk_watch():
    c, _sent, _l = _collector([90, 90])
    try:
        d = paths.cleanup_inbox()
        d.mkdir(parents=True)
        (d / "a.json").write_text("[1, 2, 3]")  # valid JSON, not a summary
        (d / "b.json").write_text("{not json")
        (d / "c.json").write_text('{"id": "c", "steps": "oops", "error": "boom"}')
        _cycle(c)
        msgs = _disk_msgs(c)
        assert msgs.count("unreadable cleanup summary") == 2
        assert "cleanup finished" in msgs and "disk free space below a line" in msgs
        assert sorted(p.name for p in d.iterdir()) == ["a.bad", "b.bad"]
        _cycle(c)  # nothing is retried
        assert _disk_msgs(c).count("unreadable cleanup summary") == 2
    finally:
        c.close()


def test_a_run_that_never_reports_is_noticed_once():
    c, _sent, _l = _collector([300, 300])
    try:
        cleanup_ipc.save_state(
            {"run_id": "gone", "last_start_epoch": time.time() - 600, "reported": False}
        )
        _cycle(c)
        _cycle(c)
        assert _disk_msgs(c).count("cleanup ended without summary") == 1
    finally:
        c.close()


def test_rollback_keeps_inbox_files_and_drops_the_launch(monkeypatch):
    c, _sent, launched = _collector([40])
    f = cleanup_ipc.write_inbox({"id": "x", "steps": []})
    try:
        monkeypatch.setattr(
            c.store, "insert_coverage", lambda *_a: (_ for _ in ()).throw(RuntimeError("db"))
        )
        _cycle(c)
        assert launched == [] and f is not None and f.exists()
        assert "last_level" not in cleanup_ipc.load_state()
        assert c.disk.level == "ok"  # rolled back, so the drop is reported again
    finally:
        c.close()


def test_launch_failure_is_logged_in_the_next_cycle():
    c, _sent, _l = _collector([40, 40])

    def boom(_level, _run_id):
        raise OSError("no python")

    c.launch_cleanup = boom
    try:
        _cycle(c)
        assert c.selfmon.failures.get("cleanup") == 1
        _cycle(c)
        assert "cleanup launch failed" in _disk_msgs(c)
    finally:
        c.close()


def test_unreadable_disk_logs_rarely_and_never_costs_the_cycle():
    c, _sent, _l = _collector([])

    def boom(_p):
        raise OSError("no such volume")

    c.disk_reader = boom
    try:
        for _ in range(12):
            _cycle(c)
        assert _disk_msgs(c).count("disk read failed") == 2  # 1st and 10th failure
        assert c.cycles == 12 and c.selfmon.failures.get("cycle") is None
    finally:
        c.close()


def test_disabled_disk_watch_reads_nothing():
    c, _sent, launched = _collector([])
    c.cfg.disk.enabled = False
    try:
        _cycle(c)  # the reader would raise StopIteration if called
        assert launched == [] and json.loads(paths.status_file().read_text())["disk"] is None
    finally:
        c.close()


# ------------------------------------------------------------------------------------ status
def test_status_disk_line():
    base = {"warn_gb": 100.0, "clean_gb": 50.0, "urgent_gb": 20.0, "auto_clean": True}
    assert cli._disk_line(base) == "  disk: not read yet (warn <100, clean <50, urgent <20 GB)"
    ok = cli._disk_line({**base, "level": "ok", "free_gb": 276.0, "total_gb": 926.0})
    assert ok == "  disk: 276 GB free of 926 GB (warn <100, clean <50, urgent <20 GB)"
    urgent = {**base, "level": "urgent", "free_gb": 6.7, "total_gb": 926.0, "since_utc": "t1"}
    assert "URGENT since t1" in cli._disk_line(urgent)
    assert "--worktrees" not in cli._disk_line(urgent)  # no roots configured
    line = cli._disk_line({**urgent, "worktrees_configured": True, "cleanup": {"running": True}})
    assert "--worktrees" in line and line.endswith("cleanup running")
    assert "automatic cleanup is off" in cli._disk_line({**urgent, "auto_clean": False})
    assert cli._disk_line({"free_gb": 1.0, "level": "ok"}).startswith("  disk: 1 GB free")
