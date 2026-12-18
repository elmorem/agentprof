"""Steward: fseventsd restart, docker context, Spotlight check; modes, cooldowns, caps, off."""

from __future__ import annotations

import json
import os
import subprocess
import time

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
        self.answers = {
            "sudo": (0, "", ""),
            "pgrep -x fseventsd": (0, "222\n", ""),
            "pgrep -x docker": (1, "", ""),
            "pgrep -f": (1, "", ""),  # no test runs
            "context use": (0, "", ""),
            "info": (0, "28.0\n", ""),
            "mdfind": (0, "0\n", ""),
            **answers,
        }

    def __call__(self, argv, *, timeout):
        self.calls.append(list(argv))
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
