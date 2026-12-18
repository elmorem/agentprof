"""Steward: fseventsd restart, docker context, Spotlight check; modes, cooldowns, caps, off."""

from __future__ import annotations

import json
import subprocess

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
    """Fake command runner: answers by the command's first words; records every call."""

    def __init__(self, **answers) -> None:
        self.calls: list[list[str]] = []
        self.answers = {
            "sudo": (0, "", ""),
            "pgrep -x": (0, "222\n", ""),
            "pgrep -f": (1, "", ""),  # no test runs
            "info": (0, "28.0\n", ""),
            "context use": (0, "", ""),
            "mdfind": (0, "0\n", ""),
            **answers,
        }

    def __call__(self, argv, *, timeout):
        self.calls.append(list(argv))
        line = " ".join(argv)
        for key in ("sudo", "pgrep -x", "pgrep -f", "context use", "info", "mdfind"):
            words = key.split()
            if all(w in line for w in words):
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


def _steward(cfg: StewardConfig, run: Runner | None = None, tmp_path=None, **kw):
    clock = Clock()
    s = steward.Steward(lambda: cfg, run=run or Runner(), now=clock, **kw)
    return s, clock


def _watch(gb: float, pid: int = 111) -> dict:
    return {"fseventsd": {"seen": True, "gb": gb, "pid": pid, "over": gb >= 3}}


def _run_minutes(s, clock, minutes: float, *, level=2, gb=4.0, step_s=5.0):
    out = []
    for _ in range(int(minutes * 60 / step_s)):
        clock.t += step_s
        out += s.step(pressure_level=level, compressor_bytes=20 * GB, watch=_watch(gb))
    return out


# ------------------------------------------------------------------------------------ fseventsd
def test_fseventsd_waits_for_sustained_pressure_then_dry_runs_once_per_cooldown():
    s, clock = _steward(_cfg())
    assert _run_minutes(s, clock, 9.5) == []  # not yet 10 minutes
    (d,) = _run_minutes(s, clock, 1)
    assert (d.name, d.mode, d.outcome) == ("fseventsd-restart", "dry-run", "would")
    assert d.reason["gb"] == 4.0 and d.reason["pressure_minutes"] >= 10
    assert "would restart fseventsd" in d.note[0]
    assert _run_minutes(s, clock, 60) == []  # cooldown (120 min)
    assert "cooldown" in s.snapshot()["fseventsd"]["waiting"]
    assert not any("sudo" in c[0] for c in s.run.calls)  # dry run never runs the command


def test_fseventsd_ignores_small_daemon_or_broken_pressure_spell():
    s, clock = _steward(_cfg())
    assert _run_minutes(s, clock, 15, gb=2.5) == []  # under over_gb
    _run_minutes(s, clock, 8)
    _run_minutes(s, clock, 1, level=1)  # pressure ended: the count starts again
    assert _run_minutes(s, clock, 8) == []


def test_fseventsd_on_restarts_with_the_exact_command_then_verifies_a_new_pid():
    run = Runner()
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    (d,) = _run_minutes(s, clock, 10.1)
    assert (d.outcome, d.mode) == ("done", "on")
    assert ["/usr/bin/sudo", "-n", "/usr/bin/killall", "fseventsd"] in run.calls
    clock.t += 61
    (v,) = s.step(pressure_level=1, compressor_bytes=10 * GB, watch={})
    assert v.outcome == "verified" and v.result["new_pid"] == 222 and v.result["old_pid"] == 111
    assert v.result["compressor_gb_after"] == 10.0 and v.note is None


def test_fseventsd_not_verified_when_the_same_pid_is_still_there():
    run = Runner(**{"pgrep -x": (0, "111\n", "")})
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    _run_minutes(s, clock, 10.1)
    clock.t += 61
    (v,) = s.step(pressure_level=1, compressor_bytes=0, watch={})
    assert v.outcome == "not-verified" and "did not come back" in v.note[0]


def test_fseventsd_failure_without_the_sudo_rule_tells_mark():
    run = Runner(sudo=(1, "", "sudo: a password is required\n"))
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    (d,) = _run_minutes(s, clock, 10.1)
    assert d.outcome == "failed" and "password is required" in d.result["stderr"]
    assert "sudo killall fseventsd" in d.note[1]
    assert _run_minutes(s, clock, 30) == []  # a failure counts against the cooldown too


def test_daily_cap_and_history_from_before_a_restart():
    cfg = _cfg(**{"fseventsd.cooldown_min": 1.0, "fseventsd.max_per_day": 2})
    s, clock = _steward(cfg)
    s.load_history(
        [("fseventsd-restart", clock.t - 3600), ("fseventsd-restart", clock.t - 2 * 86400)]
    )
    assert len(_run_minutes(s, clock, 10.5)) == 1  # one from history + this one = cap of 2
    assert _run_minutes(s, clock, 30) == []
    assert "daily cap of 2" in s.snapshot()["fseventsd"]["waiting"]


def test_mode_off_and_the_off_switch_stop_actions_but_not_a_pending_check():
    s, clock = _steward(_cfg(**{"fseventsd.mode": "off"}))
    assert _run_minutes(s, clock, 15) == []
    run = Runner()
    s, clock = _steward(_cfg(**{"fseventsd.mode": "on"}), run)
    _run_minutes(s, clock, 10.1)
    steward.off_file().write_text("off\n")
    clock.t += 61
    (v,) = s.step(pressure_level=2, compressor_bytes=0, watch=_watch(5))
    assert v.outcome == "verified"  # the check of a done restart still completes
    assert _run_minutes(s, clock, 300) == []
    assert s.snapshot()["off"] is True


def test_settings_are_read_on_every_step():
    cfg = _cfg(**{"fseventsd.mode": "off"})
    holder = {"cfg": cfg}
    clock = Clock()
    s = steward.Steward(lambda: holder["cfg"], run=Runner(), now=clock)
    assert _run_minutes(s, clock, 11) == []
    holder["cfg"] = _cfg(**{"fseventsd.mode": "dry-run"})
    assert len(_run_minutes(s, clock, 0.1)) == 1


# ------------------------------------------------------------------------------------ docker context
def _docker(tmp_path, current: str | None, mode="dry-run", run=None, monkeypatch=None):
    cfgfile = tmp_path / "docker-config.json"
    cfgfile.write_text(json.dumps({"currentContext": current} if current else {}))
    cfg = _cfg(**{"fseventsd.mode": "off", "docker_context.mode": mode})
    run = run or Runner()
    clock = Clock()
    s = steward.Steward(lambda: cfg, run=run, now=clock, docker_config=cfgfile)
    return s, clock, run


@pytest.fixture
def docker_cli(monkeypatch):
    monkeypatch.setattr(steward.cleanup, "which", lambda tool: "/usr/local/bin/docker")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)


def test_docker_context_on_target_does_nothing(tmp_path, docker_cli):
    s, _, run = _docker(tmp_path, "dockerbox")
    assert s.step(pressure_level=1, compressor_bytes=0, watch={}) == []
    assert run.calls == []
    assert s.snapshot()["docker_context"]["current"] == "dockerbox"


def test_docker_context_dry_run_then_on_switches_back(tmp_path, docker_cli):
    s, _, run = _docker(tmp_path, "desktop-linux")
    (d,) = s.step(pressure_level=1, compressor_bytes=0, watch={})
    assert (d.name, d.outcome) == ("docker-context", "would")
    assert d.reason == {"current": "desktop-linux", "want": "dockerbox"}
    assert not any("use" in c for c in run.calls)
    s, _, run = _docker(tmp_path, "desktop-linux", mode="on")
    (d,) = s.step(pressure_level=1, compressor_bytes=0, watch={})
    assert d.outcome == "done" and "switched docker back" in d.note[0]
    assert ["/usr/local/bin/docker", "context", "use", "dockerbox"] in run.calls


def test_docker_context_waits_for_test_runs_and_an_answering_target(tmp_path, docker_cli):
    s, clock, _ = _docker(tmp_path, "desktop-linux", mode="on",
                          run=Runner(**{"pgrep -f": (0, "4242\n4343\n", "")}))  # fmt: skip
    assert s.step(pressure_level=1, compressor_bytes=0, watch={}) == []
    assert s.snapshot()["docker_context"]["waiting"] == "2 test run(s) active"
    s, clock, run = _docker(tmp_path, "desktop-linux", mode="on", run=Runner(info=(1, "", "boom")))
    assert s.step(pressure_level=1, compressor_bytes=0, watch={}) == []
    assert s.snapshot()["docker_context"]["waiting"] == "dockerbox not answering"
    n = len(run.calls)
    clock.t += 30
    s.step(pressure_level=1, compressor_bytes=0, watch={})
    assert len(run.calls) == n  # checked at most every check_every_s


def test_docker_context_missing_config_means_default(tmp_path, docker_cli):
    s, _, _ = _docker(tmp_path, None)
    assert s.current_context() == "default"


# ------------------------------------------------------------------------------------ spotlight
def test_spotlight_reports_an_indexed_folder_once(tmp_path):
    folder = tmp_path / "code"
    folder.mkdir()
    cfg = _cfg(
        **{
            "fseventsd.mode": "off",
            "spotlight.mode": "on",
            "spotlight.exclude": [str(folder), str(tmp_path / "gone")],
        }
    )
    run = Runner(mdfind=(0, "482\n", ""))
    clock = Clock()
    s = steward.Steward(lambda: cfg, run=run, now=clock)
    (d,) = s.step(pressure_level=1, compressor_bytes=0, watch={})
    assert (d.name, d.outcome) == ("spotlight-check", "needs-you")
    assert "Search Privacy" in d.note[1]
    assert s.snapshot()["spotlight"]["paths"] == {str(folder): True, str(tmp_path / "gone"): None}
    assert run.calls[-1][-1] == "kMDItemFSSize >= 0"
    clock.t += 7 * 3600
    assert s.step(pressure_level=1, compressor_bytes=0, watch={}) == []  # still indexed: no repeat


def test_spotlight_not_indexed_is_quiet(tmp_path):
    cfg = _cfg(
        **{"fseventsd.mode": "off", "spotlight.mode": "on", "spotlight.exclude": [str(tmp_path)]}
    )
    s = steward.Steward(lambda: cfg, run=Runner(), now=Clock())
    assert s.step(pressure_level=1, compressor_bytes=0, watch={}) == []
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
    ],
)
def test_steward_settings_fail_closed(write_config, toml, path, expected):
    write_config(toml)
    obj = config.load().steward
    for part in path.split("."):
        obj = getattr(obj, part)
    assert obj == expected


def test_steward_mode_is_a_live_setting():
    assert settings.registry()["steward.fseventsd.mode"].live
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
    c.open()
    sent: list = []
    c.steward_notify_fn = lambda t, m: sent.append((t, m))
    return c, sent


def test_collector_records_and_announces_decisions(monkeypatch):
    c, sent = _collector()
    try:
        d = steward.Decision("fseventsd-restart", "dry-run", "would", {"gb": 4.0}, {"mode": "dry-run"},
                             note=("title", "message"))  # fmt: skip
        monkeypatch.setattr(c.steward, "step", lambda **_kw: [d])
        c.cycle()
        row = c.store.conn.execute("SELECT name, mode, outcome, reason_json FROM action").fetchone()
        assert tuple(row[:3]) == ("fseventsd-restart", "dry-run", "would")
        assert json.loads(row[3]) == {"gb": 4.0}
        assert sent == [("title", "message")]
        log = c.store.conn.execute(
            "SELECT message FROM collector_log WHERE component='steward'"
        ).fetchall()
        assert [r[0] for r in log] == ["fseventsd-restart: would"]
        out = ap("actions").stdout
        assert "fseventsd-restart" in out and "would" in out and "gb 4.0" in out
        assert "steward: fseventsd restart dry-run" in ap("status").stdout
    finally:
        c.close()


def test_collector_survives_a_steward_failure(monkeypatch):
    c, _ = _collector()
    try:
        monkeypatch.setattr(c.steward, "step", lambda **_kw: 1 / 0)
        n = c.cycles
        c.cycle()
        assert c.cycles == n + 1 and c.last_sample_utc is not None
        log = c.store.conn.execute(
            "SELECT message FROM collector_log WHERE component='steward'"
        ).fetchall()
        assert [r[0] for r in log] == ["steward step failed"]
    finally:
        c.close()


def test_collector_loads_cooldowns_from_the_action_table(monkeypatch):
    c, _ = _collector()
    d = steward.Decision("fseventsd-restart", "on", "done", {}, {})
    monkeypatch.setattr(c.steward, "step", lambda **_kw: [d])
    c.cycle()
    c.close()
    c2, _ = _collector()
    try:
        assert len(c2.steward.history["fseventsd-restart"]) == 1
    finally:
        c2.close()


def test_cli_steward_off_on_and_status():
    assert "OFF" in ap("steward", "off").stdout + ap("steward").stdout
    assert steward.off_file().exists()
    assert ap("steward", "on").returncode == 0 and not steward.off_file().exists()
    assert json.loads(ap("steward", "--json").stdout)["fseventsd"] == "dry-run"
    assert "no database" in ap("actions").stderr or paths.db_path().exists()


def test_export_redacts_paths_in_actions(monkeypatch, tmp_path):
    import os
    import sqlite3
    import zipfile

    c, _ = _collector()
    home_path = os.path.expanduser("~/_code/secret-folder")
    d = steward.Decision("spotlight-check", "on", "needs-you", {"indexed": [home_path]},
                         {"exclude": [home_path]})  # fmt: skip
    monkeypatch.setattr(c.steward, "step", lambda **_kw: [d])
    c.cycle()
    c.close()
    zp = tmp_path / "x.zip"
    assert ap("export", "--out", str(zp)).returncode == 0
    with zipfile.ZipFile(zp) as z:
        (tmp_path / "db").write_bytes(z.read("agentprof-redacted.db"))
    conn = sqlite3.connect(tmp_path / "db")
    rows = conn.execute("SELECT reason_json, settings_json FROM action").fetchall()
    assert rows
    assert os.path.expanduser("~") not in str(rows)
