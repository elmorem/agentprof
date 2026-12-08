"""Pile-ups: many copies of one program (the az pile-ups of 2026-12-05 and 2026-12-07)."""

from __future__ import annotations

import json

from agentprof import config
from agentprof.collector import Collector
from agentprof.config import PileupConfig, load
from agentprof.sampler.pileup import PileupWatch, command_label
from agentprof.sampler.procs import ProcRecord

MB = 1024**2
AZ_ARGV = [
    "/opt/homebrew/Cellar/python@3.13/3.13.11/Frameworks/Python.framework/Versions/3.13/"
    "Resources/Python.app/Contents/MacOS/Python",
    "-Im",
    "azure.cli",
    "monitor",
    "log-analytics",
    "query",
    "-w",
    "1f3c-secret-ish-workspace",
    "--analytics-query",
    "AppTraces | take 5",
]


def procs(name: str, n: int, *, start: int = 1000, mb: int = 376, ppid: int = 1) -> list:
    return [ProcRecord(start + i, ppid, i, name, mb * MB) for i in range(n)]


def shells(n: int, start: int = 50_000) -> list:
    return [ProcRecord(start + i, 1, i, "zsh", 3 * MB) for i in range(n)]


def watch(**kw) -> PileupWatch:
    argv = {}
    w = PileupWatch(PileupConfig(**kw), lambda pid: argv.get(pid, AZ_ARGV))
    return w


# ----------------------------------------------------------------------------- command labels
def test_label_keeps_command_words_and_drops_values():
    assert command_label(AZ_ARGV) == "Python -m azure.cli monitor log-analytics query"


def test_label_script_and_c_and_plain_programs():
    assert (
        command_label(["/usr/bin/python3", "/x/y/tools/check.py", "--selftest"])
        == "python3 check.py"
    )
    assert command_label(["python3", "-c", "print(1)"]) == "python3 -c"
    assert command_label(["/usr/bin/grep", "-r", "needle", "/big"]) == "grep"
    assert command_label(["node", "/a/b/server.js", "serve"]) == "node server.js serve"
    assert command_label([]) == "?"


def test_label_never_keeps_paths_urls_or_long_tokens():
    label = command_label(["tool", "run", "https://x.example/api", "a" * 60])
    assert label == "tool run"


# ------------------------------------------------------------------------------ state machine
def test_a_large_steady_crowd_never_alerts():
    w = watch()
    for minute in range(40):
        assert w.observe(f"t{minute}", minute * 60.0, procs("node", 111, mb=40)) == []


def test_growth_over_the_baseline_alerts_with_commands_and_parents():
    w = watch()
    assert w.observe("t0", 0.0, procs("Python", 3)) == []
    sh = shells(40)
    pile = [ProcRecord(1000 + i, sh[i].pid, i, "Python", 376 * MB) for i in range(40)]
    ev = w.observe("t1", 60.0, pile + sh)
    assert [e["kind"] for e in ev] == ["warn"]
    e = ev[0]
    assert (e["name"], e["count"], e["baseline"]) == ("Python", 40, 3)
    assert e["commands"] == [
        {"command": "Python -m azure.cli monitor log-analytics query", "count": 40}
    ]
    assert e["parents"] == [{"name": "zsh", "count": 40}]
    assert "secret" not in json.dumps(e)
    assert "Python -m azure.cli" in e["message"]


def test_small_processes_do_not_count_as_a_pile_up():
    w = watch()
    w.observe("t0", 0.0, procs("zsh", 2, mb=3))
    assert w.observe("t1", 60.0, procs("zsh", 80, mb=3)) == []  # 80 x 3 MB < 2 GB


def test_warns_again_only_after_more_growth_then_clears():
    w = watch()
    w.observe("t0", 0.0, procs("Python", 2))
    assert [e["kind"] for e in w.observe("t1", 60.0, procs("Python", 40))] == ["warn"]
    assert w.observe("t2", 120.0, procs("Python", 50)) == []  # < 1.5 x 40
    assert [e["kind"] for e in w.observe("t3", 180.0, procs("Python", 60))] == ["worse"]
    for k in range(5):  # one low walk (or five) is not the end of it
        assert w.observe(f"t4.{k}", 240.0 + k, procs("Python", 5)) == []
    assert [e["kind"] for e in w.observe("t5", 250.0, procs("Python", 5))] == ["clear"]
    assert w.observe("t6", 300.0, procs("Python", 5)) == []


def test_a_brief_dip_does_not_clear_or_re_warn():
    w = watch()
    w.observe("t0", 0.0, procs("Python", 2))
    assert [e["kind"] for e in w.observe("t1", 60.0, procs("Python", 40))] == ["warn"]
    assert w.observe("t2", 65.0, procs("Python", 3)) == []
    assert w.observe("t3", 70.0, procs("Python", 42)) == []


def test_baseline_forgets_after_the_window():
    w = watch(window_min=5)
    w.observe("t0", 0.0, procs("Python", 2))
    for m in range(1, 8):  # a slow climb to 30 copies, but the baseline follows it up
        assert w.observe(f"t{m}", m * 60.0, procs("Python", 2 + m * 4)) == []


def test_a_failing_cmdline_read_falls_back_to_the_name():
    w = PileupWatch(PileupConfig(), lambda pid: (_ for _ in ()).throw(OSError("gone")))
    w.observe("t0", 0.0, procs("Python", 1))
    e = w.observe("t1", 60.0, procs("Python", 40))[0]
    assert e["commands"] == [{"command": "Python", "count": 40}]


# ----------------------------------------------------------------------------------- config
def test_config_section_and_bad_values_fall_back(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '[pileup]\ngrowth = 2\nwindow_min = "x"\nrenotify_factor = 0.5\nmin_total_gb = 4\n'
    )
    cfg = load(p)
    assert cfg.pileup.growth == 30 and cfg.pileup.window_min == 30.0
    assert cfg.pileup.renotify_factor == 1.5 and cfg.pileup.min_total_gb == 4.0


# ------------------------------------------------------------------------------------ collector
def test_collector_logs_and_notifies_a_pile_up():
    cfg = config.load()
    cfg.collect.docker_enabled = False
    cfg.collect.proc_interval_s = 0
    cfg.collect.system_interval_s = 0
    c = Collector(cfg)
    c.open()
    c.sysprocs.run_ps = lambda: "  104     1     0 1024 03:18 /System/smalld\n"
    c.sysprocs.start_top = lambda: (_ for _ in ()).throw(OSError("no top in tests"))
    sent: list = []
    c.pileup_notify_fn = lambda t, m: sent.append((t, m))
    c.procs.cmdline_of = lambda pid: AZ_ARGV
    real = c.procs.sample
    calls = {"n": 0}

    def sample(*a, **kw):
        rows, pst = real(*a, **kw)
        calls["n"] += 1
        if calls["n"] > 1:  # the second walk finds 40 extra copies
            pst.procs = [*pst.procs, *procs("FakeAz", 40, start=900_000)]
        return rows, pst

    c.procs.sample = sample
    try:
        c.cycle()
        c.cycle()
        assert c.store is not None
        rows = [
            (r[0], r[1], json.loads(r[2]))
            for r in c.store.conn.execute(
                "SELECT level, message, detail_json FROM collector_log WHERE component='pileup'"
            )
        ]
        assert [(lvl, msg) for lvl, msg, _ in rows] == [("warn", "process pile-up")]
        assert rows[0][2]["name"] == "FakeAz" and rows[0][2]["count"] == 40
        assert len(sent) == 1 and sent[0][0].startswith("40 FakeAz processes")
    finally:
        c.close()


def test_a_crowd_already_there_at_start_is_its_own_baseline():
    w = watch()
    assert w.observe("t0", 0.0, procs("Python", 40)) == []  # collector (re)start: no history
    assert w.observe("t1", 60.0, procs("Python", 45)) == []
