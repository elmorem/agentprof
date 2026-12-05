"""Disk free-space lines: levels, hysteresis, rollback, config, collector wiring, status."""

from __future__ import annotations

import json
import time

from agentprof import cleanup, cli, config, paths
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
    assert "Clearing caches" in on and "agentprof cleanup" in off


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
    cfg.disk.interval_s = 5  # validated minimum; tests force each check below
    c = Collector(cfg)
    c.open()
    sent: list = []
    launched: list = []
    c.disk_notify_fn = lambda t, m: sent.append((t, m))
    c.launch_cleanup = lambda level: launched.append(level)
    sizes = iter(free_gb)
    c.disk_reader = lambda _p: r(next(sizes))
    return c, sent, launched


def _cycle(c: Collector) -> None:
    c.next_disk_mono = 0  # due every cycle in tests
    c.cycle()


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
        assert [m for _, m, _ in _disk_rows(c)] == ["disk free space below a line"]
        assert len(sent) == 1 and launched == []
        status = json.loads(paths.status_file().read_text())
        assert status["disk"]["level"] == "warn" and status["disk"]["free_gb"] == 90.0
        _cycle(c)  # clean: start a cleanup
        assert launched == ["clean"]
        assert cleanup.load_state()["last_level"] == "clean"
        assert [m for _, m, _ in _disk_rows(c)][-1] == "cleanup started"
        _cycle(c)  # still clean, inside the cooldown: nothing new
        assert launched == ["clean"] and len(sent) == 2
        _cycle(c)  # urgent: worse than the last run, so the cooldown is skipped
        assert launched == ["clean", "urgent"] and len(sent) == 3
    finally:
        c.close()


def test_cooldown_expires_and_auto_clean_off_never_launches():
    st = {"last_start_epoch": time.time() - 7 * 3600, "last_level": "clean"}
    d = DiskConfig()
    assert cleanup.should_launch(d, "clean", st, time.time())
    assert not cleanup.should_launch(
        d, "clean", {**st, "last_start_epoch": time.time()}, time.time()
    )
    assert not cleanup.should_launch(DiskConfig(auto_clean=False), "urgent", {}, time.time())
    assert not cleanup.should_launch(d, "warn", {}, time.time())


def test_running_cleanup_is_not_started_twice():
    c, _sent, launched = _collector([40])
    try:
        with cleanup.CleanupLock():
            _cycle(c)
        assert launched == []
        assert "last_level" not in cleanup.load_state()  # not recorded, so it retries
    finally:
        c.close()


def test_inbox_summary_is_logged_once_and_removed():
    c, _sent, _l = _collector([300, 300])
    try:
        summary = {
            "id": "1-2",
            "level": "clean",
            "freed_u64": 3 * GIB,
            "free_after_u64": 300 * GIB,
            "steps": [
                {"name": "npm", "status": "done"},
                {"name": "nuget", "status": "skipped_busy"},
            ],
        }
        f = cleanup.write_inbox(summary)
        assert f is not None and f.exists()
        _cycle(c)
        rows = [d for _, m, d in _disk_rows(c) if m == "cleanup finished"]
        assert rows == [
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
            }
        ]
        assert not f.exists()
        _cycle(c)
        assert len([1 for _, m, _ in _disk_rows(c) if m == "cleanup finished"]) == 1
    finally:
        c.close()


def test_launch_failure_is_logged_not_raised():
    c, _sent, _l = _collector([40])

    def boom(_level):
        raise OSError("no python")

    c.launch_cleanup = boom
    try:
        _cycle(c)
        assert c.selfmon.failures.get("cleanup") == 1
        assert [m for _, m, _ in _disk_rows(c)][-1] == "cleanup launch failed"
    finally:
        c.close()


def test_reader_failure_does_not_cost_the_cycle():
    c, _sent, _l = _collector([])

    def boom(_p):
        raise OSError("statvfs failed")

    c.disk_reader = boom
    try:
        _cycle(c)
        assert c.selfmon.failures.get("disk") == 1
        assert c.cycles == 1 and c.selfmon.failures.get("cycle") is None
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
    urgent = cli._disk_line(
        {**base, "level": "urgent", "free_gb": 6.7, "total_gb": 926.0, "since_utc": "t1"}
    )
    assert "URGENT since t1" in urgent and "--worktrees" in urgent
