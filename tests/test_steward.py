"""Steward: fseventsd restart, docker context, Spotlight check; modes, cooldowns, caps, off."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from agentprof import config, paths, settings, steward
from agentprof.collector import Collector
from agentprof.config import StewardConfig
from helpers import ap

GB = 1024**3


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Runner:
    """Fake command runner: answers by the command's words; records every call."""

    def __init__(self, **answers) -> None:
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []
        self.answers = {
            "sudo": (0, "", ""),
            "pgrep -x fseventsd": (0, "222\n", ""),
            "pgrep -x docker": (1, "", ""),
            "pgrep -f": (1, "", ""),  # no test runs
            "context use": (0, "", ""),
            "info": (0, "28.0\n", ""),
            "mdfind": (0, "0\n", ""),
            "build-server": (0, "", ""),
            "launchctl": (0, "", ""),
            "lsof": (0, "", ""),
            **answers,
        }

    def __call__(self, argv, *, timeout, **kw):
        self.calls.append(list(argv))
        self.kwargs.append(kw)
        line = " ".join(argv)
        for key in self.answers:
            if all(w in line for w in key.split()):
                rc, out, err = self.answers[key]
                return subprocess.CompletedProcess(argv, rc, out, err)
        raise AssertionError(f"unexpected command {line}")


def _cfg(**over) -> StewardConfig:
    st = StewardConfig()
    st.docker_context.mode = "off"
    st.spotlight.mode = "off"
    st.compiler_servers.mode = "off"
    st.docker_box.mode = "off"
    st.hung_tests.mode = "off"  # never scan the real machine in a test
    for path, value in over.items():
        obj = st
        *parts, last = path.split(".")
        for p in parts:
            obj = getattr(obj, p)
        setattr(obj, last, value)
    return st


def _steward(cfg, run=None, *, cfg_fn=None, docker_config=None):
    clock = Clock()
    s = steward.Steward(
        cfg_fn or (lambda: cfg),
        run=run or Runner(),
        now=clock,
        awake=clock,
        executor=steward.SyncExecutor(),
        docker_config=docker_config,
    )
    return s, clock


def _ctx(level=2, gb=4.0, *, age=5.0, gap=False, pid=111, compressor=20 * GB):
    daemons = {"fseventsd": {"seen": True, "gb": gb, "pid": pid}} if gb else {}
    return steward.StepContext(level, compressor, daemons, age, gap)


def _steps(s, clock, minutes, step_s=5.0, **ctx):
    """Step for ``minutes``; a job planned in one step is recorded at the next (as in the
    collector), so this returns everything decided in the period."""
    out = []
    for _ in range(int(minutes * 60 / step_s)):
        clock.t += step_s
        out += s.step(_ctx(**ctx))
    return out


def _two_steps(s, **ctx):
    ctx.setdefault("level", 1)
    return s.step(_ctx(**ctx)) + s.step(_ctx(**ctx))


# ------------------------------------------------------------------------------------ fseventsd
def test_fseventsd_waits_for_sustained_pressure_then_dry_runs_once_per_cooldown():
    s, clock = _steward(_cfg())
    assert _steps(s, clock, 9.5) == []  # not yet 10 minutes
    (d,) = _steps(s, clock, 1)
    assert (d.name, d.mode, d.outcome) == ("fseventsd-restart", "dry-run", "would")
    assert d.reason["gb"] == 4.0 and d.reason["pressure_minutes"] >= 10
    assert "would restart fseventsd" in d.note[0]
    assert _steps(s, clock, 60) == []  # cooldown (120 min)
    assert "cooldown" in s.snapshot()["fseventsd"]["waiting"]
    assert not any("sudo" in c[0] for c in s.run.calls)  # dry run never runs the command


def test_fseventsd_ignores_a_small_daemon():
    s, clock = _steward(_cfg())
    assert _steps(s, clock, 15, gb=2.5) == []


def test_a_brief_dip_below_warning_does_not_reset_the_spell_but_a_minute_does():
    s, clock = _steward(_cfg())
    _steps(s, clock, 6)
    _steps(s, clock, 0.5, level=1)  # 30 s of normal: same spell
    assert len(_steps(s, clock, 4.5)) == 1
    s, clock = _steward(_cfg())
    _steps(s, clock, 8)
    _steps(s, clock, 1.1, level=1)  # over a minute of normal: the spell ended
    assert _steps(s, clock, 8) == []


def test_sleep_or_a_sampling_gap_starts_the_count_again():
    s, clock = _steward(_cfg())
    _steps(s, clock, 1)
    clock.t += 8 * 3600  # the collector's awake clock would not move; the gap is flagged
    assert s.step(_ctx(gap=True)) == []
    assert s.pressure_minutes() == 0.0
    assert _steps(s, clock, 9) == []  # needs ten fresh minutes
    assert len(_steps(s, clock, 1.2)) == 1


def test_unknown_pressure_level_counts_as_not_under_pressure():
    s, clock = _steward(_cfg())
    _steps(s, clock, 5)
    _steps(s, clock, 1.1, level=None)
    assert s.pressure_minutes() == 0.0


def test_a_stale_or_missing_reading_never_triggers_a_restart():
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}))
    assert _steps(s, clock, 15, age=300.0) == []
    assert s.snapshot()["fseventsd"]["waiting"] == "no fresh fseventsd reading"
    assert _steps(s, clock, 15, age=None) == []
    assert not any("sudo" in c[0] for c in s.run.calls)


def test_fseventsd_on_restarts_with_the_exact_command_then_verifies_a_new_pid():
    run = Runner()
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    (d,) = _steps(s, clock, 10.2)
    assert (d.outcome, d.mode) == ("done", "on") and d.duration_ms is not None
    assert ["/usr/bin/sudo", "-n", "/usr/bin/killall", "fseventsd"] in run.calls
    clock.t += 61
    (v,) = _two_steps(s, compressor=10 * GB)
    assert v.outcome == "verified" and v.run_id == d.run_id
    assert v.result["new_pid"] == 222 and v.result["old_pid"] == 111
    assert v.result["compressor_gb_after"] == 10.0 and v.note is None


def test_fseventsd_not_verified_when_the_same_pid_is_still_there():
    run = Runner(**{"pgrep -x fseventsd": (0, "111\n", "")})
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    _steps(s, clock, 10.2)
    clock.t += 61
    (v,) = _two_steps(s)
    assert v.outcome == "not-verified" and "did not come back" in v.note[0]


def test_fseventsd_failure_without_the_sudo_rule_tells_mark():
    run = Runner(sudo=(1, "", "sudo: a password is required\n"))
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    (d,) = _steps(s, clock, 10.2)
    assert d.outcome == "failed" and "password is required" in d.result["stderr"]
    assert "sudo killall fseventsd" in d.note[1]
    assert _steps(s, clock, 30) == []  # a failure counts against the cooldown too


def test_daily_cap_and_history_from_before_a_restart():
    s, clock = _steward(_cfg(**{"fseventsd.cooldown_min": 1.0, "fseventsd.max_per_day": 2}))
    s.load_history([
        {"name": "fseventsd-restart", "mode": "dry-run", "target": "", "outcome": "would",
         "run_id": "a", "epoch": clock.t - 3600, "reason": {}},
        {"name": "fseventsd-restart", "mode": "dry-run", "target": "", "outcome": "would",
         "run_id": "b", "epoch": clock.t - 2 * 86400, "reason": {}},
    ])  # fmt: skip
    assert len(_steps(s, clock, 10.5)) == 1  # one from history + this one = cap of 2
    assert _steps(s, clock, 30) == []
    assert "daily cap of 2" in s.snapshot()["fseventsd"]["waiting"]


def test_dry_run_history_does_not_delay_the_first_real_action():
    holder = {"cfg": _cfg()}
    s, clock = _steward(None, cfg_fn=lambda: holder["cfg"])
    assert len(_steps(s, clock, 10.5)) == 1  # a dry run: 2 h cooldown, for dry runs only
    holder["cfg"] = _cfg(**{"fseventsd.mode": "on"})
    (d,) = _steps(s, clock, 0.2)
    assert d.outcome == "done"


def test_a_restart_just_before_a_collector_restart_still_gets_its_check():
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}))
    s.load_history([
        {"name": "fseventsd-restart", "mode": "on", "target": "", "outcome": "done",
         "run_id": "r1", "epoch": clock.t - 30, "reason": {"pid": 111}},
    ])  # fmt: skip
    clock.t += 31
    (v,) = _two_steps(s)
    assert (v.outcome, v.run_id) == ("verified", "r1")


def test_mode_off_and_the_off_switch_stop_actions_but_not_a_pending_check():
    s, clock = _steward(_cfg(**{"fseventsd.mode": "off"}))
    assert _steps(s, clock, 15) == []
    run = Runner()
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    _steps(s, clock, 10.2)
    steward.off_file().write_text("off\n")
    clock.t += 61
    (v,) = _two_steps(s, level=2, gb=5)
    assert v.outcome == "verified"  # the check of a done restart still completes
    assert _steps(s, clock, 300, gb=5) == []
    assert s.snapshot()["off"] is True


def test_settings_are_read_on_every_step():
    holder = {"cfg": _cfg(**{"fseventsd.mode": "off"})}
    s, clock = _steward(None, cfg_fn=lambda: holder["cfg"])
    assert _steps(s, clock, 11) == []
    holder["cfg"] = _cfg(**{"fseventsd.mode": "dry-run"})
    assert len(_steps(s, clock, 0.2)) == 1


def test_banners_are_rate_limited_per_action_but_decisions_are_all_recorded():
    s, clock = _steward(_cfg(**{"fseventsd.cooldown_min": 1.0, "fseventsd.max_per_day": 50}))
    decided = _steps(s, clock, 15)
    assert len(decided) >= 3
    assert len([d for d in decided if d.note]) == 1  # one banner per 10 minutes


def test_a_job_that_raises_is_reported_and_tried_again_later():
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}))

    def boom(argv, *, timeout):
        raise ValueError("worker blew up")  # not an OSError: escapes the job

    s.run = boom
    assert _steps(s, clock, 11) == []
    assert len(s.errors) == 1 and "ValueError" in s.errors[0]
    assert _steps(s, clock, 5.2) == []  # tried again after 5 minutes, not every cycle
    assert len(s.errors) == 2


def test_thread_executor_runs_jobs_off_the_calling_thread():
    import threading

    ex = steward.ThreadExecutor()
    seen = []
    ex.submit("x", lambda: seen.append(threading.current_thread().name) or steward.JobResult())
    ex.submit("y", lambda: 1 / 0)
    deadline = time.monotonic() + 5
    got: list = []
    while len(got) < 2 and time.monotonic() < deadline:
        got += ex.drain()
        time.sleep(0.01)
    assert seen == ["agentprof-steward"]
    assert isinstance(dict(got)["y"], ZeroDivisionError)


# ------------------------------------------------------------------------------------ docker context
@pytest.fixture
def docker_cli(monkeypatch):
    monkeypatch.setattr(steward.procenv, "which", lambda tool: "/usr/local/bin/docker")
    for v in ("DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_CONFIG"):
        monkeypatch.delenv(v, raising=False)


def _docker(tmp_path, current, mode="dry-run", run=None):
    cfgfile = tmp_path / "docker-config.json"
    cfgfile.write_text(json.dumps({"currentContext": current} if current else {}))
    cfg = _cfg(**{"fseventsd.mode": "off", "docker_context.mode": mode})
    return _steward(cfg, run or Runner(), docker_config=cfgfile)


def test_docker_context_on_target_does_nothing(tmp_path, docker_cli):
    s, _ = _docker(tmp_path, "dockerbox")
    assert _two_steps(s) == [] and s.run.calls == []
    assert s.snapshot()["docker_context"]["current"] == "dockerbox"


def test_docker_context_dry_run_then_on_switches_back(tmp_path, docker_cli):
    s, _ = _docker(tmp_path, "desktop-linux")
    (d,) = _two_steps(s)
    assert (d.name, d.outcome, d.target) == ("docker-context", "would", "dockerbox")
    assert d.reason == {"current": "desktop-linux", "want": "dockerbox"}
    assert not any("use" in c for c in s.run.calls)
    s, _ = _docker(tmp_path, "desktop-linux", mode="on")
    (d,) = _two_steps(s)
    assert d.outcome == "done" and "switched docker back" in d.note[0]
    assert ["/usr/local/bin/docker", "context", "use", "dockerbox"] in s.run.calls
    info = next(c for c in s.run.calls if "info" in c)
    assert info[:4] == ["/usr/local/bin/docker", "--context", "dockerbox", "info"]


@pytest.mark.parametrize(
    ("answers", "waiting"),
    [
        ({"pgrep -f": (0, "4242\n4343\n", "")}, "2 test run(s) active"),
        ({"pgrep -x docker": (0, "777\n", "")}, "1 docker command(s) running"),
        ({"pgrep -f": (2, "", "pgrep: bad regex")}, "could not check for test runs"),
        ({"info": (1, "", "boom")}, "dockerbox not answering"),
    ],
)
def test_docker_context_waits_when_switching_could_break_work(
    tmp_path, docker_cli, answers, waiting
):
    s, _ = _docker(tmp_path, "desktop-linux", mode="on", run=Runner(**answers))
    assert _two_steps(s) == []
    assert s.snapshot()["docker_context"]["waiting"] == waiting
    assert not any("use" in c for c in s.run.calls)


def test_docker_context_backs_off_while_the_target_is_down(tmp_path, docker_cli):
    s, clock = _docker(tmp_path, "desktop-linux", mode="on", run=Runner(info=(1, "", "")))

    def probes():
        return len([c for c in s.run.calls if "info" in c])

    _two_steps(s)
    assert probes() == 1
    clock.t += 90
    _two_steps(s)
    assert probes() == 1  # the next probe after 2 minutes, not 1
    clock.t += 60
    _two_steps(s)
    assert probes() == 2  # then 4 minutes
    clock.t += 200
    _two_steps(s)
    assert probes() == 2


def test_docker_context_stands_down_when_the_environment_overrides_it(
    tmp_path, docker_cli, monkeypatch
):
    monkeypatch.setenv("DOCKER_CONTEXT", "desktop-linux")
    s, _ = _docker(tmp_path, "desktop-linux", mode="on")
    assert _two_steps(s) == [] and s.run.calls == []
    assert "DOCKER_CONTEXT" in s.snapshot()["docker_context"]["waiting"]


def test_docker_config_env_points_at_another_folder(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(json.dumps({"currentContext": "other"}))
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    assert steward.DockerContext().current() == "other"
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "none"))
    assert steward.DockerContext().current() == "default"


def test_test_run_pattern_matches_real_command_lines():
    import re

    rx = re.compile(steward.TEST_RUN_RE)
    for cmd in ("/x/.venv/bin/python -m pytest tests", "uv run pytest -x", "dotnet test X.sln",
                "/usr/share/dotnet/testhost.dll", "node node_modules/.bin/jest", "npx vitest run",
                "python manage.py test", "go test ./...", "cargo test", "make test"):  # fmt: skip
        assert rx.search(cmd), cmd
    for cmd in ("vim pytest-notes.md", "docker compose up", "node server.js"):
        assert not rx.search(cmd), cmd


# ------------------------------------------------------------------------------------ spotlight
def test_spotlight_first_check_waits_then_reports_an_indexed_folder_once(tmp_path):
    folder = tmp_path / "code"
    folder.mkdir()
    cfg = _cfg(**{"fseventsd.mode": "off", "spotlight.mode": "on",
                  "spotlight.exclude": [str(folder), str(tmp_path / "gone")]})  # fmt: skip
    s, clock = _steward(cfg, Runner(mdfind=(0, "482\n", "")))
    assert _two_steps(s) == [] and s.run.calls == []  # not in the first 10 minutes
    clock.t += 601
    (d,) = _two_steps(s)
    assert (d.name, d.outcome, d.target) == ("spotlight-check", "needs-you", str(folder))
    assert "Search Privacy" in d.note[1]
    assert s.snapshot()["spotlight"]["paths"] == {str(folder): True, str(tmp_path / "gone"): None}
    assert s.run.calls[-1][-1] == "kMDItemFSSize >= 0"
    clock.t += 7 * 3600
    assert _two_steps(s) == []  # still indexed: no repeat


def test_spotlight_with_no_folders_or_none_indexed_is_quiet(tmp_path):
    s, clock = _steward(_cfg(**{"fseventsd.mode": "off", "spotlight.mode": "on"}))
    clock.t += 601
    assert _two_steps(s) == [] and s.run.calls == []  # the default: no folders
    cfg = _cfg(**{"fseventsd.mode": "off", "spotlight.mode": "on",
                  "spotlight.exclude": [str(tmp_path)]})  # fmt: skip
    s, clock = _steward(cfg)
    _two_steps(s)
    clock.t += 601
    assert _two_steps(s) == []
    assert s.snapshot()["spotlight"]["paths"] == {str(tmp_path): False}


# ------------------------------------------------------------------------------------ settings
@pytest.mark.parametrize(
    ("toml", "path", "expected"),
    [
        ('[steward.fseventsd]\nmode = "yes"\n', "fseventsd.mode", "off"),  # unknown: never on
        ('[steward.spotlight]\nmode = "dry-run"\n', "spotlight.mode", "off"),
        ("[steward.fseventsd]\nover_gb = -1\n", "fseventsd.over_gb", 3.0),
        ("[steward.fseventsd]\nmax_per_day = 2.5\n", "fseventsd.max_per_day", 3),
        (
            '[steward.docker_context]\ncontext = "x; rm -rf /"\n',
            "docker_context.context",
            "dockerbox",
        ),
        ('[steward.fseventsd]\nmode = "on"\n', "fseventsd.mode", "on"),
        ("[steward]\nfseventsd = 5\n", "fseventsd.mode", "dry-run"),  # scalar for a table
    ],
)
def test_steward_settings_fail_closed(write_config, toml, path, expected):
    write_config(toml)
    obj = config.load().steward
    for part in path.split("."):
        obj = getattr(obj, part)
    assert obj == expected


def test_steward_settings_are_live_and_documented():
    reg = settings.registry()
    for key in ("steward.fseventsd.mode", "steward.fseventsd.over_gb",
                "steward.docker_context.context", "steward.spotlight.exclude"):  # fmt: skip
        assert reg[key].live and reg[key].help, key
    with pytest.raises(settings.SettingsError):
        settings.set_value("steward.fseventsd.mode", "sometimes")
    settings.set_value("steward.fseventsd.mode", '"on"')
    assert config.load().steward.fseventsd.mode == "on"


# ------------------------------------------------------------------------------------ collector + cli
def _collector():
    cfg = config.load()
    cfg.collect.docker_enabled = False
    cfg.disk.enabled = False
    c = Collector(cfg)
    c.steward.executor = steward.SyncExecutor()
    c.open()
    sent: list = []
    c.steward_notify_fn = lambda t, m: sent.append((t, m))
    return c, sent


def _steward_log(c) -> list[str]:
    return [
        r[0]
        for r in c.store.conn.execute(
            "SELECT message FROM collector_log WHERE component='steward' ORDER BY id"
        )
    ]


def test_collector_records_and_announces_decisions(monkeypatch):
    c, sent = _collector()
    try:
        d = steward.Decision("fseventsd-restart", "dry-run", "would", {"gb": 4.0},
                             {"mode": "dry-run"}, note=("title", "message"))  # fmt: skip
        monkeypatch.setattr(c.steward, "step", lambda ctx: [d])
        c.cycle()
        row = c.store.conn.execute(
            "SELECT name, mode, outcome, reason_json, run_id FROM action"
        ).fetchone()
        assert tuple(row[:3]) == ("fseventsd-restart", "dry-run", "would")
        assert json.loads(row[3]) == {"gb": 4.0} and row[4] == d.run_id
        assert sent == [("title", "message")]
        assert _steward_log(c) == ["fseventsd-restart: would"]
        out = ap("actions").stdout
        assert "fseventsd-restart" in out and "would" in out and "gb 4.0" in out
        assert "steward: fseventsd restart dry-run" in ap("status").stdout
    finally:
        c.close()


def test_collector_hands_the_steward_a_context(monkeypatch):
    c, _ = _collector()
    seen: list = []
    try:
        monkeypatch.setattr(c.steward, "step", lambda ctx: seen.append(ctx) or [])
        c.cycle()
        (ctx,) = seen
        assert ctx.gap is False and isinstance(ctx.daemons, dict)
    finally:
        c.close()


def test_collector_survives_a_steward_failure(monkeypatch):
    c, _ = _collector()
    try:
        monkeypatch.setattr(c.steward, "step", lambda ctx: 1 / 0)
        n = c.cycles
        c.cycle()
        assert c.cycles == n + 1 and c.last_sample_utc is not None
        assert _steward_log(c) == ["steward step failed"]
    finally:
        c.close()


def test_collector_logs_failed_jobs(monkeypatch):
    c, _ = _collector()
    try:
        c.steward.errors.append("docker-context: RuntimeError('x')")
        monkeypatch.setattr(c.steward, "step", lambda ctx: [])
        c.cycle()
        assert _steward_log(c) == ["steward job failed"]
    finally:
        c.close()


def test_collector_loads_cooldowns_and_a_pending_check_from_the_action_table(monkeypatch):
    c, _ = _collector()
    d = steward.Decision("fseventsd-restart", "on", "done", {"pid": 5}, {})
    monkeypatch.setattr(c.steward, "step", lambda ctx: [d])
    c.cycle()
    c.close()
    c2, _ = _collector()
    try:
        assert len(c2.steward.history[("fseventsd-restart", "on", "")]) == 1
        restart = next(a for a in c2.steward.actions if a.name == "fseventsd-restart")
        assert restart.verify and restart.verify["run_id"] == d.run_id
    finally:
        c2.close()


def test_the_action_table_refuses_unknown_outcomes(store):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        store.insert_action({"ts_utc": "2026-12-18T00:00:00Z", "run_id": "x", "name": "n",
                             "mode": "on", "outcome": "maybe"})  # fmt: skip


def test_cli_steward_off_on_and_status():
    r = ap("steward", "off")
    assert "OFF" in ap("steward").stdout and str(steward.off_file()) in r.stdout
    assert steward.off_file().exists()
    assert ap("steward", "on").returncode == 0 and not steward.off_file().exists()
    assert json.loads(ap("steward", "--json").stdout)["fseventsd"] == "dry-run"
    assert "no database" in ap("actions").stderr or paths.db_path().exists()


def test_export_redacts_paths_in_actions_and_steward_log(monkeypatch, tmp_path):
    import sqlite3
    import zipfile

    c, _ = _collector()
    secret = os.path.expanduser("~/_code/secret-folder")
    d = steward.Decision("spotlight-check", "on", "needs-you",
                         {"indexed": ["~/_code/secret-folder"]}, {"exclude": [secret]},
                         target="~/_code/secret-folder")  # fmt: skip
    monkeypatch.setattr(c.steward, "step", lambda ctx: [d])
    c.cycle()
    c.close()
    zp = tmp_path / "x.zip"
    assert ap("export", "--out", str(zp)).returncode == 0
    with zipfile.ZipFile(zp) as z:
        (tmp_path / "db").write_bytes(z.read("agentprof-redacted.db"))
    conn = sqlite3.connect(tmp_path / "db")
    rows = conn.execute("SELECT target, reason_json, settings_json FROM action").fetchall()
    logs = conn.execute(
        "SELECT detail_json FROM collector_log WHERE component='steward'"
    ).fetchall()
    assert rows and logs
    assert "secret-folder" not in str(rows) and "secret-folder" not in str(logs)
    assert "[path:" in str(rows)


# ------------------------------------------------------------------------------------ compiler servers
ROOT = "/usr/local/share/dotnet"


class Procs:
    """A fake process list for the compiler-server scan."""

    def __init__(self, *servers, builds=0):
        self.servers = list(servers)
        self.builds = builds

    def __call__(self):
        return {"servers": [dict(s) for s in self.servers], "builds": self.builds}


def _server(pid=500, gb=9.0, cpu=100.0, kind="vbcscompiler", sdk="10.0.401"):
    return {"pid": pid, "started": 1.0, "kind": kind, "gb": gb, "cpu_s": cpu,
            "root": ROOT, "sdk": sdk}  # fmt: skip


@pytest.fixture
def fake_dotnet(monkeypatch):
    real = os.path.exists
    monkeypatch.setattr(steward.os.path, "exists", lambda p: p == f"{ROOT}/dotnet" or real(p))


def _cs(procs, run=None, **over):
    cfg = _cfg(**{"fseventsd.mode": "off", "compiler_servers.mode": "on", **over})
    s, clock = _steward(cfg, run or Runner())
    cs = next(a for a in s.actions if a.name == "compiler-servers")
    cs.scan = procs
    return s, clock, cs


def _minutes(s, clock, minutes, level=2, gap=False):
    out = []
    for _ in range(int(minutes)):
        clock.t += 61
        out += s.step(_ctx(level=level, gb=0, gap=gap))
    return out


def _shutdowns(run):
    return [(c, kw) for c, kw in zip(run.calls, run.kwargs, strict=True) if "build-server" in c]


def test_an_idle_big_server_is_shut_down_with_its_own_sdk_then_checked(fake_dotnet, monkeypatch):
    pinned = []
    real_run = Runner()

    def run(argv, *, timeout, **kw):
        if "build-server" in argv:
            pinned.append(json.loads(Path(kw["cwd"], "global.json").read_text()))
        return real_run(argv, timeout=timeout, **kw)

    procs = Procs(_server())
    s, clock, _ = _cs(procs, run)
    assert _minutes(s, clock, 9) == []  # idle, but not yet 10 minutes
    (d,) = _minutes(s, clock, 3)
    assert (d.name, d.outcome, d.target) == ("compiler-servers", "done", "")
    ((cmd, _),) = _shutdowns(real_run)
    assert cmd == [f"{ROOT}/dotnet", "build-server", "shutdown", "--vbcscompiler", "--msbuild"]
    assert pinned == [{"sdk": {"version": "10.0.401", "rollForward": "disable"}}]
    assert d.reason["idle"][0]["pid"] == 500 and d.reason["sdks"] == [f"{ROOT} 10.0.401"]
    procs.servers.clear()  # it stopped
    (v,) = _minutes(s, clock, 2)
    assert (v.outcome, v.run_id) == ("verified", d.run_id)


def test_cooldown_and_cap_hold_when_a_server_will_not_stop(fake_dotnet):
    s, clock, _ = _cs(Procs(_server()))
    decided = _minutes(s, clock, 40)
    assert [d.outcome for d in decided] == ["done", "not-verified"]  # once per 30 min
    assert len(_shutdowns(s.run)) == 1
    later = _minutes(s, clock, 25)  # past the cooldown: one more try
    assert [d.outcome for d in later] == ["done", "not-verified"]


def test_the_shutdown_records_every_server_it_reaches(fake_dotnet):
    procs = Procs(
        _server(), _server(pid=501, gb=1.0, kind="msbuild"), _server(pid=502, sdk="9.0.100")
    )
    procs.servers[2]["cpu_s"] = 0
    s, clock, _ = _cs(procs)
    (d,) = [x for x in _minutes(s, clock, 12) if x.outcome == "done"]
    assert {r["pid"] for r in d.reason["reached"]} == {500, 501, 502}
    assert d.reason["sdks"] == [f"{ROOT} 10.0.401", f"{ROOT} 9.0.100"]
    assert len(_shutdowns(s.run)) == 2  # one per SDK


def test_slow_cpu_creep_still_breaks_the_quiet_stretch():
    procs = Procs(_server())
    s, clock, cs = _cs(procs, **{"compiler_servers.mode": "dry-run"})
    for _ in range(15):  # 0.3 s a minute: each step small, together real work
        procs.servers[0]["cpu_s"] += 0.3
        clock.t += 61
        s.step(_ctx(gb=0))
    assert cs.status.get("idle_gb", 0) == 0 or cs.status["idle_gb"] < 9


def test_a_busy_or_small_server_is_left_alone():
    procs = Procs(_server(gb=2.0), _server(pid=501))
    s, clock, _ = _cs(procs)
    for _ in range(15):  # pid 501 keeps compiling: its CPU time moves every minute
        procs.servers[1]["cpu_s"] += 5
        clock.t += 61
        assert s.step(_ctx(gb=0)) == []
    assert not _shutdowns(s.run)


@pytest.mark.parametrize(
    ("level", "builds", "waiting"),
    [(2, 1, "1 build(s) running"), (1, 0, "memory pressure is normal")],
)
def test_nothing_is_shut_down_while_a_build_runs_or_without_pressure(level, builds, waiting):
    s, clock, cs = _cs(Procs(_server(), builds=builds))
    assert _minutes(s, clock, 15, level=level) == []
    assert cs.status["waiting"] == waiting
    assert not _shutdowns(s.run)


def test_without_the_pressure_condition_it_acts_on_idle_servers_any_time(fake_dotnet):
    s, clock, _ = _cs(Procs(_server()), **{"compiler_servers.only_under_pressure": False})
    assert [d.outcome for d in _minutes(s, clock, 12, level=1)] == ["done"]


def test_compiler_servers_dry_run_never_runs_the_command():
    s, clock, _ = _cs(Procs(_server()), **{"compiler_servers.mode": "dry-run"})
    (d,) = _minutes(s, clock, 12)
    assert d.outcome == "would" and "would stop idle compiler servers" in d.note[0]
    assert not _shutdowns(s.run)


def test_unknown_sdk_or_missing_dotnet_fails_without_running_anything():
    srv = _server()
    srv["root"] = srv["sdk"] = None
    s, clock, _ = _cs(Procs(srv))
    (d,) = _minutes(s, clock, 12)
    assert d.outcome == "failed" and not _shutdowns(s.run)


def test_the_off_switch_stops_compiler_server_shutdowns():
    s, clock, cs = _cs(Procs(_server()))
    steward.off_file().write_text("off\n")
    assert _minutes(s, clock, 15) == []
    assert cs.status["waiting"] == "off"


def test_a_pending_check_survives_a_collector_restart():
    s, clock, _ = _cs(Procs(_server()))
    s.load_history([{"name": "compiler-servers", "mode": "on", "target": "", "outcome": "done",
                     "run_id": "r9", "epoch": clock.t - 10,
                     "reason": {"idle": [{"pid": 500, "started": 1.0}]}}])  # fmt: skip
    clock.t += 30
    (v,) = _two_steps(s, gb=0)
    assert (v.outcome, v.run_id, v.result["still_running"]) == ("not-verified", "r9", [500])


@pytest.mark.parametrize(
    "cmd",
    [
        "dotnet build X.sln",
        "/usr/local/share/dotnet/dotnet test",
        "dotnet watch",
        "dotnet restore",
        "dotnet ef database update",
        "dotnet exec /sdk/10.0.401/MSBuild.dll proj",
        "/x/dotnet /sdk/10.0.401/Roslyn/bincore/csc.dll /noconfig",
        "dotnet /ext/Microsoft.CodeAnalysis.Workspaces.MSBuild.BuildHost.dll",
    ],
)
def test_build_pattern_matches_builds(cmd):
    assert steward.BUILD_RE.search(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "dotnet /sdk/10.0.401/Roslyn/bincore/VBCSCompiler.dll -pipename:x",
        "dotnet /sdk/MSBuild.dll /nologo /nodemode:1 /nodeReuse:true",
        "dotnet run --project Api",
    ],  # a long-running service (young runs count; see scan)
)
def test_build_pattern_ignores_servers_and_services(cmd):
    assert not steward.BUILD_RE.search(cmd)


def test_sdk_is_read_from_the_server_dll_path():
    assert steward._sdk_of(["/usr/local/share/dotnet/dotnet",
                            "/usr/local/share/dotnet/sdk/10.0.401/Roslyn/bincore/VBCSCompiler.dll"]) == (
        "/usr/local/share/dotnet", "10.0.401")  # fmt: skip
    assert steward._sdk_of(["dotnet", "relative/MSBuild.dll"]) == (None, None)


def test_scan_build_servers_runs_on_this_machine():
    r = steward.scan_build_servers()
    assert set(r) == {"servers", "builds"} and isinstance(r["builds"], int)


# ------------------------------------------------------------------------------------ docker box
def _box(run, **over):
    cfg = _cfg(**{"fseventsd.mode": "off", "docker_box.mode": "on",
                  "docker_box.launch_agent": "local.dockerbox-portfwd", **over})  # fmt: skip
    s, clock = _steward(cfg, run)
    return s, clock, next(a for a in s.actions if a.name == "docker-box")


@pytest.fixture
def docker_box_cli(monkeypatch):
    monkeypatch.setattr(steward.procenv, "which", lambda tool: "/usr/local/bin/docker")


def _kicks(run):
    return [c for c in run.calls if c[0] == "/bin/launchctl"]


def test_box_defaults_are_off_and_use_the_docker_context_name():
    st = StewardConfig()
    assert st.docker_box.mode == "off" and st.docker_box.launch_agent == ""
    assert steward.DockerBox.context_of(st) == "dockerbox"


def test_box_restart_after_three_failed_probes_then_verified(docker_box_cli):
    run = Runner(info=(1, "", "Cannot connect to the Docker daemon"))
    s, clock, _ = _box(run)
    assert _minutes(s, clock, 3) == []
    (d,) = _minutes(s, clock, 1)
    assert (d.name, d.outcome, d.target) == ("docker-box", "done", "dockerbox")
    assert _kicks(run) == [["/bin/launchctl", "kickstart", "-k",
                            f"gui/{os.getuid()}/local.dockerbox-portfwd"]]  # fmt: skip
    run.answers["info"] = (0, "28.0\n", "")  # the forwarder came back
    (v,) = _minutes(s, clock, 2)
    assert (v.outcome, v.run_id) == ("verified", d.run_id)


def test_box_waits_for_running_tests_before_a_restart(docker_box_cli):
    run = Runner(info=(1, "", "Cannot connect"), **{"pgrep -f": (0, "4242\n", "")})
    s, clock, box = _box(run)
    assert _minutes(s, clock, 6) == []
    assert box.status["waiting"] == "1 test run(s) active" and not _kicks(run)


def test_box_missing_cli_or_context_is_not_a_failure(monkeypatch):
    monkeypatch.setattr(steward.procenv, "which", lambda tool: None)
    s, clock, box = _box(Runner())
    assert _minutes(s, clock, 6) == [] and box.failed == 0
    assert "cannot check" in box.status["waiting"]
    monkeypatch.setattr(steward.procenv, "which", lambda tool: "/usr/local/bin/docker")
    run = Runner(info=(1, "", 'context "dockerbox" does not exist'))
    s, clock, box = _box(run)
    assert _minutes(s, clock, 6) == [] and box.failed == 0 and not _kicks(run)


def test_box_failures_before_a_sleep_do_not_count_after_it(docker_box_cli):
    run = Runner(info=(1, "", "Cannot connect"))
    s, clock, box = _box(run, **{"docker_box.failures": 4})
    _minutes(s, clock, 3)  # 3 failed probes; the 3rd is recorded at the next step
    clock.t += 3600
    s.step(_ctx(level=1, gb=0, gap=True))  # records the 3rd, then the gap resets the count
    assert box.failed == 0
    assert _minutes(s, clock, 2) == [] and not _kicks(run)


def test_box_timeouts_count_as_down(docker_box_cli):
    def run(argv, *, timeout, **kw):
        if "info" in argv:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 1, "", "")

    s, clock, box = _box(run)
    _minutes(s, clock, 3)
    assert box.failed == 2


def test_box_answering_resets_the_count_and_reports_channels(docker_box_cli):
    run = Runner(**{"pgrep -f": (0, "4242\n", ""),
                    "lsof": (0, "ssh 4242 x /Users/m/.dockerbox/docker.sock\n" * 7, "")})  # fmt: skip
    s, clock, box = _box(run, **{"docker_box.master_pattern": "ControlMaster=yes.*dockerbox"})
    _minutes(s, clock, 3)
    assert box.status == {"answers": True, "failed": 0, "channels": 7}
    assert not _kicks(run)


def test_box_without_a_launch_agent_only_reports(docker_box_cli):
    run = Runner(info=(1, "", "Cannot connect"))
    s, clock, box = _box(run, **{"docker_box.launch_agent": ""})
    assert _minutes(s, clock, 6) == [] and not _kicks(run)
    assert "report only" in box.status["waiting"]


def test_box_dry_run_and_cooldown(docker_box_cli):
    run = Runner(info=(1, "", "Cannot connect"))
    s, clock, _ = _box(run, **{"docker_box.mode": "dry-run"})
    assert [d.outcome for d in _minutes(s, clock, 10)] == ["would"]  # 15-minute cooldown
    assert not _kicks(run)


def test_box_not_verified_when_still_down(docker_box_cli):
    run = Runner(info=(1, "", "Cannot connect"))
    s, clock, _ = _box(run)
    _minutes(s, clock, 4)
    (v,) = _minutes(s, clock, 2)
    assert v.outcome == "not-verified" and "still down" in v.note[0]


@pytest.mark.parametrize(
    ("toml", "attr", "expected"),
    [
        ('[steward.docker_box]\nlaunch_agent = "x; rm"\n', "launch_agent", ""),
        ("[steward.docker_box]\nfailures = 0\n", "failures", 3),
        ('[steward.compiler_servers]\nmode = "yes"\n', None, "off"),
    ],
)
def test_phase2_settings_fail_closed(write_config, toml, attr, expected):
    write_config(toml)
    st = config.load().steward
    value = st.compiler_servers.mode if attr is None else getattr(st.docker_box, attr)
    assert value == expected


def test_watch_flags_a_down_box_and_too_many_channels(store):
    from agentprof import watchreport

    status = {"steward": {"docker_box": {"mode": "dry-run", "answers": False, "failed": 4,
                                         "channels": 180}}}  # fmt: skip
    _, found = watchreport.assess(config.load(), store, status, time.time() - 1800)
    msgs = {f.key: f.message for f in found}
    assert msgs["docker.box_down"] == "dockerbox failed 4 probes in a row"
    assert msgs["docker.channels"] == "the dockerbox link holds 180 open channels"


B = "/opt/homebrew/Cellar/dotnet/10.0.401/libexec"


@pytest.mark.parametrize(
    ("cmdline", "kind", "sdk"),
    [
        (
            [f"{B}/dotnet", f"{B}/sdk/10.0.401/Roslyn/bincore/VBCSCompiler.dll", "-pipename:x"],
            "vbcscompiler",
            (B, "10.0.401"),
        ),
        (
            [f"{B}/sdk/10.0.401/Roslyn/bincore/VBCSCompiler", "-pipename:x"],
            "vbcscompiler",
            (B, "10.0.401"),
        ),
        (
            [
                f"{B}/dotnet",
                f"{B}/sdk/10.0.401/MSBuild.dll",
                "/nologo",
                "/nodemode:1",
                "/nodeReuse:true",
            ],
            "msbuild",
            (B, "10.0.401"),
        ),
        # a build's own MSBuild (no /nodemode:) is not a reusable node
        ([f"{B}/dotnet", f"{B}/sdk/10.0.401/MSBuild.dll", "proj.csproj"], None, None),
        # a shell or a search that only mentions the name (seen live on 2026-12-20)
        (["/bin/zsh", "-c", "ps ax | grep VBCSCompiler"], None, None),
        (["/usr/bin/grep", "-E", "VBCSCompiler|MSBuild.dll.*nodemode"], None, None),
        ([], None, None),
    ],
)
def test_server_kind_looks_at_the_program_not_the_text(cmdline, kind, sdk):
    assert steward.server_kind(cmdline) == kind
    if sdk:
        assert steward._sdk_of(cmdline) == sdk


# ------------------------------------------------------------------------------------ hung tests
H = 3600.0


def _p(ppid, argv, cpu=1.0, started=1_000_000.0 - 20 * H, name=None, sid=None):
    return {"ppid": ppid, "argv": argv, "name": name or argv[0].rsplit("/", 1)[-1], "cpu_s": cpu,
            "started": started, "sid": sid}  # fmt: skip


def _orphan_run(pid=53973):
    """The 12-22 case: `uv run pytest tests` whose session died; uv reparented to launchd."""
    return {
        1: _p(0, ["/sbin/launchd"]),
        pid: _p(1, ["/Users/m/.local/bin/uv", "run", "pytest", "tests", "-q"], sid=777),
        pid + 1: _p(
            pid, ["/w/.venv/bin/python", "/w/.venv/bin/pytest", "tests"], cpu=40.0, sid=777
        ),
    }


class Stopper:
    def __init__(self, survive=()):
        self.calls, self.survive = [], set(survive)

    def __call__(self, targets, *, grace_s):
        self.calls.append(([p for p, _ in targets], grace_s))
        left = [p for p, _ in targets if p in self.survive]
        return {"terminated": [p for p, _ in targets], "killed": left, "gone": [], "denied": [],
                "left": left}  # fmt: skip


def _ht(procs, stop=None, jobs=(), **over):
    from agentprof import roles

    cfg = _cfg(**{"fseventsd.mode": "off", "hung_tests.mode": "on", **over})
    s, clock = _steward(cfg)
    ht = next(a for a in s.actions if a.name == "hung-tests")
    ht.scan = lambda: {"procs": {k: dict(v) for k, v in procs.items()}, "launchd_jobs": set(jobs)}
    ht.stop = stop or Stopper()
    ht.classifier = roles.Classifier.default()
    return s, clock, ht


def _runs(procs, jobs=()):
    return {r["pid"]: r for r in steward.test_runs(procs, None, set(jobs))}


def test_test_runs_finds_the_run_in_any_language_and_whether_its_session_is_gone():
    procs = {
        **_orphan_run(),
        10: _p(1, ["/Applications/iTerm.app/Contents/MacOS/iTerm2"]),
        11: _p(10, ["/bin/zsh", "-l"], sid=11),
        12: _p(11, ["/u/.local/share/claude/versions/2.1.341"], sid=11),
        13: _p(12, ["/bin/zsh", "-c", "cargo test"], sid=11),
        14: _p(13, ["cargo", "test"], sid=11),
        15: _p(14, ["/t/target/debug/deps/x-1234", "--test-threads", "4"], sid=11),
        20: _p(11, ["go", "test", "./..."], sid=11),  # typed in a terminal: someone is there
        30: _p(1, ["/bin/sh", "-c", "npx jest"], sid=30),
        31: _p(30, ["node", "/p/node_modules/jest/bin/jest.js"], sid=30),
    }
    runs = _runs(procs)
    assert set(runs) == {53973, 14, 20, 31}
    assert runs[53973]["orphaned"] and runs[53973]["members"] == [53973, 53974]
    assert runs[53973]["cpu_s"] == 41.0 and runs[53973]["chain"] == []
    assert not runs[14]["orphaned"] and 15 in runs[14]["members"]  # an agent's live run
    assert not runs[20]["orphaned"]  # under a terminal
    assert runs[31]["orphaned"] and runs[31]["chain"] == [30]  # the sh that started it goes too


def test_a_launcher_that_runs_other_work_is_never_stopped():
    procs = {
        1: _p(0, ["/sbin/launchd"]),
        40: _p(1, ["bash", "ci.sh"], sid=40),  # a CI script: a slow suite and a deploy step
        41: _p(40, ["go", "test", "./..."], sid=40),
        42: _p(40, ["rsync", "-a", "out/", "host:/srv"], cpu=500.0, sid=40),
        50: _p(1, ["make", "-j4", "all"], sid=50),
        51: _p(50, ["cargo", "test"], sid=50),
        52: _p(50, ["cc", "-c", "big.c"], sid=50),  # other work under the same make
        60: _p(1, ["/bin/sh", "-c", "npx jest"], sid=60),
        61: _p(60, ["node", "/p/node_modules/jest/bin/jest.js"], sid=60),
    }
    runs = _runs(procs)
    # The script and make still run other work and lead the session: someone is waiting.
    assert not runs[41]["orphaned"] and runs[41]["chain"] == []
    assert not runs[51]["orphaned"] and runs[51]["chain"] == []
    assert runs[61]["orphaned"] and runs[61]["chain"] == [60]  # a shell only for this run goes
    stopped = {pid for r in runs.values() for pid, _ in r["targets"]}
    assert not stopped & {40, 42, 50, 52}


def test_an_open_session_or_a_launchd_job_is_not_orphaned():
    nohup = _orphan_run()
    nohup[777] = _p(1, ["/bin/zsh", "-l"], sid=777)  # the session it was started in is still open
    assert not _runs(nohup)[53973]["orphaned"]
    assert not _runs(_orphan_run(), jobs={53973})[53973]["orphaned"]  # launchd runs it as a job
    watch = _orphan_run()
    watch[53973]["argv"] = ["npx", "jest", "--watch"]
    assert _runs(watch)[53973]["never_hung"]


def test_an_orphaned_idle_old_run_is_stopped_whole_then_checked():
    procs = _orphan_run()
    stop = Stopper()
    s, clock, _ = _ht(procs, stop)
    assert _minutes(s, clock, 29) == []  # idle, but not yet 30 minutes
    decided = []
    while not decided:
        decided = _minutes(s, clock, 1)
    (d,) = decided
    assert (d.name, d.outcome) == ("hung-tests", "done") and d.target.startswith("53973:")
    assert stop.calls == [([53973, 53974], 5.0)]
    assert d.reason["program"] == "pytest" and d.reason["ecosystem"] == "python"
    assert "stopped a hung test run" in d.note[0]
    procs.clear()  # gone
    (v,) = [x for x in _minutes(s, clock, 2) if x.outcome in ("verified", "not-verified")]
    assert (v.outcome, v.run_id) == ("verified", d.run_id)


def test_a_run_that_still_works_or_is_young_owned_or_watching_is_left_alone():
    procs = _orphan_run()
    s, clock, ht = _ht(procs)
    for _ in range(40):  # it keeps working: each minute it uses CPU
        procs[53974]["cpu_s"] += 5
        clock.t += 61
        s.step(_ctx(level=1, gb=0))
    assert ht.stop.calls == []
    spawning = _orphan_run()  # no CPU of its own, but its short-lived children come and go
    s, clock, ht = _ht(spawning)
    for n in range(40):
        spawning.pop(60000 + n - 1, None)
        spawning[60000 + n] = _p(53974, ["bats", "t.bats"], sid=777)
        clock.t += 61
        s.step(_ctx(level=1, gb=0))
    assert ht.stop.calls == []
    young = _orphan_run()
    for p in young.values():
        p["started"] = 1_000_000.0  # just started
    s, clock, ht = _ht(young)
    _minutes(s, clock, 60)
    assert ht.stop.calls == []  # 1 h old: under min_age_hours
    owned = _orphan_run()
    owned[2] = _p(1, ["/u/.local/share/claude/versions/2.1.341"])
    owned[53973]["ppid"] = 2  # its agent is alive
    s, clock, ht = _ht(owned)
    _minutes(s, clock, 60)
    assert ht.stop.calls == []


def test_hung_tests_dry_run_says_so_once_per_run_and_the_off_switch_holds(monkeypatch):
    s, clock, ht = _ht(_orphan_run(), **{"hung_tests.mode": "dry-run"})
    decided = _minutes(s, clock, 300)
    assert [d.outcome for d in decided] == ["would"] and ht.stop.calls == []
    assert "would stop a hung test run" in decided[0].note[0]
    monkeypatch.setattr(steward, "is_off", lambda: True)
    s, clock, ht = _ht(_orphan_run())
    assert _minutes(s, clock, 60) == [] and ht.stop.calls == []
    assert "off" in ht.status.get("waiting", "")


def test_one_run_per_check_and_a_daily_cap_for_all_runs():
    procs = {**_orphan_run(53973), **_orphan_run(60000), **_orphan_run(61000)}
    stop = Stopper(survive={53974, 60001, 61001})  # none will stop: each is tried and fails
    s, clock, _ = _ht(procs, stop, **{"hung_tests.max_runs_per_day": 2})
    decided = _minutes(s, clock, 40)
    stopped = [d for d in decided if d.outcome in ("done", "failed")]
    assert len(stopped) == 2  # the daily cap for all runs together
    assert len({d.target for d in stopped}) == 2  # one run per check, oldest first


def test_a_run_that_will_not_stop_is_reported_and_retried_after_its_cooldown():
    stop = Stopper(survive={53974})
    s, clock, _ = _ht(_orphan_run(), stop)
    decided = _minutes(s, clock, 40)
    failed = [d for d in decided if d.outcome == "failed"]
    assert failed and "could not stop" in failed[0].note[0]
    assert len(stop.calls) == len(failed) and len(failed) <= 3  # cooldown 5 min, 3 tries per run


def test_stop_terms_then_kills_only_matching_pids():
    sent, state = [], {1: True, 2: True, 3: False}

    def kill(pid, sig):
        sent.append((pid, int(sig)))
        if int(sig) == 15 and pid == 1:
            state[1] = False  # 1 exits on SIGTERM; 2 ignores it
        if int(sig) == 9:
            state[pid] = False

    out = steward._stop([(1, 5.0), (2, 6.0), (3, 7.0)], grace_s=1.0, kill=kill,
                        alive=lambda p, s: state[p], sleep=lambda _: None)  # fmt: skip
    assert sent == [(1, 15), (2, 15), (2, 9)]  # 3 had already gone (or its pid was reused)
    assert out == {"terminated": [1, 2], "killed": [2], "gone": [3], "denied": [], "left": []}
