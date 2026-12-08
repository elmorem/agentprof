"""Pile-ups: many copies of one program (the az pile-ups of 2026-12-05 and 2026-12-07)."""

from __future__ import annotations

import json
import sqlite3

import pytest

from agentprof import config, export, paths
from agentprof.collector import Collector
from agentprof.config import PileupConfig, load
from agentprof.sampler.pileup import PileupWatch, command_label
from agentprof.sampler.procs import ProcRecord

MB = 1024**2
NOW = 1_800_000_000.0  # wall clock in these tests
OLD = int((NOW - 3600) * 1e9)  # started an hour ago: past min_age_s
NEW = int((NOW - 10) * 1e9)  # started 10 s ago
PY = (
    "/opt/homebrew/Cellar/python@3.13/3.13.11/Frameworks/Python.framework/Versions/3.13/"
    "Resources/Python.app/Contents/MacOS/Python"
)
AZ_ARGV = [PY, "-Im", "azure.cli", "monitor", "log-analytics", "query", "-w", "1f3c-ws",
           "--analytics-query", "AppTraces | take 5"]  # fmt: skip


def procs(name: str, n: int, *, start: int = 1000, mb: int = 376, ctime: int = OLD) -> list:
    return [ProcRecord(start + i, 1, ctime + i, name, mb * MB) for i in range(n)]


def watch(argv=lambda pid: AZ_ARGV, **kw) -> PileupWatch:
    w = PileupWatch(PileupConfig(**kw), argv, wall_fn=lambda: NOW)
    w._start_minute = -100  # past the start-up warm-up unless a test checks it
    return w


def kinds(events: list[dict]) -> list[str]:
    return [e["kind"] for e in events]


def run(w: PileupWatch, minute: float, recs: list, **kw) -> list[dict]:
    ev = w.observe(f"m{minute}", minute * 60.0, recs, **kw)
    w.commit()
    return ev


# ----------------------------------------------------------------------------- command labels
@pytest.mark.parametrize(
    ("argv", "label"),
    [
        (AZ_ARGV, "Python -m azure.cli monitor log-analytics query"),
        (["/usr/bin/git", "push", "origin", "feat/secret-branch"], "git push origin"),
        (["docker", "run", "-e", "API_KEY=abc", "img"], "docker run"),
        (["/usr/bin/python3", "/x/y/tools/check.py", "--selftest"], "python3 check.py"),
        (["python3", "-W", "ignore", "-c", "print(1)"], "python3 -c"),
        (["node", "/a/b/server.js", "serve"], "node server.js"),
        (["/usr/bin/grep", "-r", "needle", "/big"], "grep"),
        ([], "?"),
    ],
)
def test_label_keeps_command_words(argv, label):
    assert command_label(argv) == label


# Each of these leaked a value in the first version (review, 2026-12-07).
LEAKS = [
    (["bash", "-lc", "cd /x && export GH_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789"], "ghp_"),
    (["python3", "-Ic", "open('/x/y').read() # tok=abc"], "tok"),
    (["curl", "https://api.x.com/v1/q?api_key=XYZ123"], "XYZ123"),
    (["python3", "/x/run.py?tok=1"], "tok"),
    (["cat", "/Users/m/divorce-settlement.pdf"], "divorce"),
    (["ruby", "-I/opt/lib/platform", "/Users/mark/secret/app.rb"], "secret"),
    (["python3", "-m", "/Users/mark/x y z"], "mark"),
    (["grep", "password", "config.yml"], "password"),
    (["rg", "SECRET_KEY", "src"], "SECRET"),
    (["echo", "ghp_" + "a" * 36], "ghp_"),
    (["mytool", "AKIAIOSFODNN7EXAMPLE"], "AKIA"),
    (["ssh", "db1.internal.corp"], "internal"),
    (["python3", "script.py", "prod", "hunter2"], "hunter2"),
    (["git", "commit", "-m", "fix the thing"], "thing"),
    (["az", "keyvault", "secret", "set", "--value", "s3cr3t"], "s3cr3t"),
    (["env", "TOKEN=abc", "run"], "abc"),
]


@pytest.mark.parametrize(("argv", "secret"), LEAKS)
def test_label_never_keeps_values(argv, secret):
    assert secret not in command_label(argv)


def test_one_off_labels_fold_into_the_name():
    # 40 copies with 40 different search terms: no term survives, even if it looked like a word.
    w = watch(argv=lambda pid: ["git", "grep", f"term{pid}"])
    run(w, 0, procs("git", 1))
    e = run(w, 1, procs("git", 40))[0]
    assert all("term" not in c["command"] for c in e["commands"])


# ------------------------------------------------------------------------------ state machine
def test_a_large_steady_crowd_never_alerts():
    w = watch()
    for minute in range(40):
        assert run(w, minute, procs("node", 111, mb=150)) == []


def test_growth_alerts_with_commands_and_parents():
    w = watch()
    run(w, 0, procs("Python", 3))
    shells = [ProcRecord(50_000 + i, 1, OLD, "zsh", 3 * MB) for i in range(40)]
    pile = [ProcRecord(1000 + i, 50_000 + i, OLD, "Python", 376 * MB) for i in range(40)]
    ev = run(w, 1, pile + shells)
    assert kinds(ev) == ["warn"]
    e = ev[0]
    assert (e["name"], e["count"], e["baseline"]) == ("Python", 40, 3)
    assert e["commands"] == [
        {"command": "Python -m azure.cli monitor log-analytics query", "count": 40}
    ]
    assert e["parents"] == [{"name": "zsh", "count": 40}]
    assert "1f3c" not in json.dumps(e) and "AppTraces" not in json.dumps(e)


def test_young_copies_do_not_count():
    """A parallel build or test fan-out: many copies, all just started, then gone."""
    w = watch()
    run(w, 0, procs("clang", 1))
    assert run(w, 1, procs("clang", 60, ctime=NEW)) == []


def test_periodic_bursts_do_not_alert():
    w = watch()
    for minute in range(60):
        on = minute % 3 == 0
        assert run(w, minute, procs("swift-frontend", 40 if on else 1, ctime=NEW)) == []


def test_small_processes_do_not_count():
    w = watch()
    run(w, 0, procs("zsh", 2, mb=3))
    assert run(w, 1, procs("zsh", 80, mb=3)) == []  # 3 MB a copy


def test_memory_gate_uses_the_extra_copies_only():
    # 100 copies of 150 MB already there; 30 more is 4.4 GB of growth, under min_total_gb=5,
    # even though all 130 together are 19 GB.
    w = watch(min_total_gb=5)
    run(w, 0, procs("node", 100, mb=150))
    assert run(w, 1, procs("node", 130, mb=150)) == []


def test_a_pile_that_stops_growing_is_not_cleared():
    w = watch()
    run(w, 0, procs("Python", 3))
    assert kinds(run(w, 1, procs("Python", 40))) == ["warn"]
    for minute in range(2, 120):  # flat for four windows
        assert run(w, minute, procs("Python", 40)) == []
    assert w.snapshot() == [{"name": "Python", "count": 40, "baseline": 3, "since_utc": "m1"}]


def test_worse_then_clear_then_quiet():
    w = watch()
    run(w, 0, procs("Python", 2))
    assert kinds(run(w, 1, procs("Python", 40))) == ["warn"]
    assert run(w, 2, procs("Python", 50)) == []  # < 1.5 x 40
    worse = run(w, 3, procs("Python", 60))
    assert kinds(worse) == ["worse"] and worse[0]["baseline"] == 2
    for k in range(5):
        assert run(w, 4 + k / 100, procs("Python", 5)) == []
    assert kinds(run(w, 4.1, procs("Python", 5))) == ["clear"]
    # Back again within the window, below the old peak: quiet. Above it: warns.
    assert run(w, 10, procs("Python", 45)) == []
    assert kinds(run(w, 11, procs("Python", 70))) == ["warn"]


def test_a_brief_dip_does_not_clear_or_re_warn():
    w = watch()
    run(w, 0, procs("Python", 2))
    assert kinds(run(w, 1, procs("Python", 40))) == ["warn"]
    assert run(w, 1.1, procs("Python", 3)) == []
    assert run(w, 1.2, procs("Python", 42)) == []


def test_a_name_that_vanishes_while_piled_up_clears():
    w = watch()
    run(w, 0, procs("Python", 2))
    run(w, 1, procs("Python", 40))
    events = [e for k in range(6) for e in run(w, 2 + k / 100, [])]
    assert kinds(events) == ["clear"]


def test_slow_growth_within_the_window_is_its_own_baseline():
    w = watch(window_min=5)
    run(w, 0, procs("Python", 2))
    for m in range(1, 16):  # +4 a minute: 62 in the end, but never 30 within 5 minutes
        assert run(w, m, procs("Python", 2 + m * 4)) == []


def test_start_up_warm_up_and_a_crowd_already_there():
    w = PileupWatch(PileupConfig(), lambda pid: AZ_ARGV, wall_fn=lambda: NOW)
    assert run(w, 0, procs("Python", 40)) == []  # collector start: its own baseline
    assert run(w, 1, procs("Python", 45)) == []
    assert run(w, 2, procs("az-new", 40)) == []  # new name, but still warming up (10 min)
    assert kinds(run(w, 11, procs("az-newer", 40))) == ["warn"]


def test_partial_walks_warn_but_never_move_or_clear():
    w = watch()
    run(w, 0, procs("Python", 2))
    assert kinds(run(w, 1, procs("Python", 40), partial=True)) == ["warn"]
    for k in range(10):  # an undercount: never a clear
        assert run(w, 2 + k / 100, procs("Python", 1), partial=True) == []
    assert w.snapshot()[0]["count"] == 40
    w2 = watch()
    run(w2, 0, procs("Python", 2))
    run(w2, 1, procs("Python", 1), partial=True)  # never lowers the baseline
    assert w2.state["Python"].minutes[-1][1] == 2


def test_rollback_raises_the_warning_again():
    w = watch()
    run(w, 0, procs("Python", 2))
    assert kinds(w.observe("t", 60.0, procs("Python", 40))) == ["warn"]
    w.rollback()  # the transaction holding the warning failed
    assert kinds(w.observe("t", 61.0, procs("Python", 40))) == ["warn"]


def test_argv_reads_are_sampled_and_time_capped():
    reads: list = []
    clock = {"t": 0.0}

    def argv(pid):
        reads.append(pid)
        clock["t"] += 0.01  # 10 ms each: the 200 ms budget allows ~20
        return AZ_ARGV

    w = PileupWatch(PileupConfig(), argv, now_fn=lambda: clock["t"], wall_fn=lambda: NOW)
    w._start_minute = -100
    run(w, 0, procs("Python", 2))
    e = run(w, 1, procs("Python", 300))[0]
    assert 15 <= len(reads) <= 25
    assert e["commands"][0]["count"] == 300  # scaled back up to the whole pile


def test_a_failing_argv_read_falls_back_to_the_name():
    w = watch(argv=lambda pid: (_ for _ in ()).throw(OSError("gone")))
    run(w, 0, procs("Python", 1))
    e = run(w, 1, procs("Python", 40))[0]
    assert e["commands"] == [{"command": "Python", "count": 40}]


def test_labels_off_gives_the_name_only():
    w = PileupWatch(PileupConfig(), lambda pid: AZ_ARGV, labels=False, wall_fn=lambda: NOW)
    w._start_minute = -100
    run(w, 0, procs("Python", 1))
    assert run(w, 1, procs("Python", 40))[0]["commands"] == [{"command": "Python", "count": 40}]


# ----------------------------------------------------------------------------------- config
def test_config_section_and_bad_values_fall_back(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '[pileup]\ngrowth = 2\nwindow_min = "x"\nrenotify_factor = 0.5\nmin_total_gb = 4\n'
        "min_age_s = -1\n"
    )
    cfg = load(p)
    assert cfg.pileup.growth == 30 and cfg.pileup.window_min == 30.0
    assert cfg.pileup.renotify_factor == 1.5 and cfg.pileup.min_total_gb == 4.0
    assert cfg.pileup.min_age_s == 180.0
    p.write_text("[pileup]\ngrowth = 40.0\n")
    assert load(p).pileup.growth == 40


# ------------------------------------------------------------------------------------ collector
def _collector(**pileup) -> tuple[Collector, list]:
    cfg = config.load()
    cfg.collect.docker_enabled = False
    cfg.collect.proc_interval_s = 0
    cfg.collect.system_interval_s = 0
    for k, v in pileup.items():
        setattr(cfg.pileup, k, v)
    c = Collector(cfg)
    c.open()
    c.sysprocs.run_ps = lambda: "  104     1     0 1024 03:18 /System/smalld\n"
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    sent: list = []
    c.pileup_notify_fn = lambda t, m: sent.append((t, m))
    c.procs.cmdline_of = lambda pid: AZ_ARGV
    c.pileup._start_minute = -100
    real = c.procs.sample
    calls = {"n": 0}

    def sample(*a, **kw):
        rows, pst = real(*a, **kw)
        calls["n"] += 1
        if calls["n"] > 1:  # later walks find 40 extra copies started long ago
            pst.procs = [*pst.procs, *procs("FakeAz", 40, start=900_000, ctime=1)]
        return rows, pst

    c.procs.sample = sample
    return c, sent


def _rows(c: Collector) -> list:
    assert c.store is not None
    return [
        (r[0], r[1], json.loads(r[2]))
        for r in c.store.conn.execute(
            "SELECT level, message, detail_json FROM collector_log WHERE component='pileup'"
        )
    ]


def test_collector_logs_notifies_and_reports_status():
    c, sent = _collector()
    try:
        c.cycle()
        c.cycle()
        rows = _rows(c)
        assert [(lvl, msg) for lvl, msg, _ in rows] == [("warn", "process pile-up")]
        assert rows[0][2]["name"] == "FakeAz" and rows[0][2]["count"] == 40
        assert len(sent) == 1 and sent[0][0].startswith("40 FakeAz processes")
        status = json.loads(paths.status_file().read_text())
        assert status["pileups"][0]["name"] == "FakeAz"
    finally:
        c.close()


def test_collector_disabled_and_notify_off():
    c, sent = _collector(enabled=False)
    try:
        c.cycle()
        c.cycle()
        assert _rows(c) == [] and sent == []
    finally:
        c.close()
    c, sent = _collector()
    c.pileup_notify_fn = None
    try:
        c.cycle()
        c.cycle()
        assert len(_rows(c)) == 1 and sent == []
    finally:
        c.close()


def test_a_failing_watch_is_logged_and_the_cycle_still_commits():
    c, _ = _collector()
    c.pileup.observe = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        c.cycle()
        assert [m for _, m, _ in _rows(c)] == ["pile-up watch failed"]
        assert c.store is not None
        q = "SELECT count(*) FROM collection_coverage WHERE cycle_ms IS NOT NULL"
        assert c.store.conn.execute(q).fetchone()[0] == 1
    finally:
        c.close()


def test_export_drops_the_command_words(tmp_path):
    c, _ = _collector()
    try:
        c.cycle()
        c.cycle()
    finally:
        c.close()
    dest = tmp_path / "out.db"
    export._scrub_db(paths.db_path(), dest)
    d = sqlite3.connect(dest)
    row = d.execute("SELECT detail_json FROM collector_log WHERE component='pileup'").fetchone()
    d.close()
    detail = json.loads(row[0])
    assert "commands" not in detail and detail["count"] == 40
