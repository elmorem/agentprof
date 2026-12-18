"""`agentprof watch`: the machine health summary that replaces a session's 30-minute check."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime

import pytest

from agentprof import clock, config, watchreport
from agentprof.collector import Collector
from helpers import ap

GIB = 1024**3


def _ok_run(argv, *, timeout):
    return subprocess.CompletedProcess(argv, 0, "28.0\n", "")


def _down_run(argv, *, timeout):
    return subprocess.CompletedProcess(argv, 1, "", "Cannot connect")


@pytest.fixture(autouse=True)
def docker_env(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(json.dumps({"currentContext": "dockerbox"}))
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.setattr(watchreport.procenv, "which", lambda tool: "/usr/local/bin/docker")
    monkeypatch.setattr(watchreport, "MEMCAP_LOG", tmp_path / "memcap.log")
    return tmp_path


def _collected():
    cfg = config.load()
    cfg.collect.docker_enabled = False
    c = Collector(cfg)
    c.open()
    c.cycle()
    return c


def _gather(store, minutes=30, run=_ok_run):
    return watchreport.gather(config.load(), store, time.time() - minutes * 60, run=run)


def test_a_quiet_machine_is_all_clear(monkeypatch):
    monkeypatch.setattr(watchreport.os, "cpu_count", lambda: 10_000)  # never flag real load
    c = _collected()
    try:
        s = _gather(c.store)
        assert s["host"]["sample_age_s"] < 60 and s["docker"]["answers"] is True
        assert s["attention"] == [] or all("pressure" in a for a in s["attention"])
        assert "agentprof watch since" in watchreport.render(s)
    finally:
        c.close()


def test_no_samples_means_the_collector_is_not_running(store):
    s = _gather(store)
    assert s["attention"][0].startswith("no host samples yet")


def test_incidents_runaways_refusals_and_repeat_sessions(store):
    now = clock.utc_now()
    store.conn.execute(
        "INSERT INTO pressure_incident (host_id, start_ts, end_ts, duration_s, span_s, max_level, "
        "critical_s, pattern) VALUES ('h', ?, ?, 1200, 1200, 4, 30, 'runaway-spike')",
        (now, now),
    )
    store.conn.execute(
        "INSERT INTO runaway (host_id, root_pid, root_ctime_ns, name, kind, first_seen_ts, "
        "flagged_ts, peak_ts, last_seen_ts, peak_footprint_u64, source) "
        "VALUES ('h', 104, 1, 'fseventsd', 'spike', ?, ?, ?, ?, ?, 'live')",
        (now, now, now, now, 35 * GIB),
    )
    for i in range(12):
        store.conn.execute(
            "INSERT INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, reason, "
            "category, claude_session_hash, source) VALUES (?, 'h', ?, 0, 'rejected', "
            "'memory_pressure', 'pytest', 'abcdef123456', 'pytest-guard')",
            (f"a{i}", now),
        )
    s = _gather(store)
    att = "; ".join(s["attention"])
    assert "a pressure incident reached critical" in att
    assert "pressure at warning for 20 min" in att
    assert "sessions refused over and over: abcdef12 12x" in att
    assert s["runaways"] == [{"name": "fseventsd", "kind": "spike", "label": None, "peak_gb": 35.0}]
    assert s["refusals"] == [{"source": "pytest-guard", "reason": "memory_pressure", "n": 12}]
    out = watchreport.render(s)
    assert "runaway spike: fseventsd 35 GB (system)" in out
    assert "guard refusals: 12 pytest-guard/memory_pressure" in out


def test_memcap_stops_are_read_in_local_time(docker_env):
    recent = datetime.fromtimestamp(time.time() - 60).strftime("%Y-%m-%dT%H:%M:%S")
    old = datetime.fromtimestamp(time.time() - 7200).strftime("%Y-%m-%dT%H:%M:%S")
    (docker_env / "memcap.log").write_text(
        f"{old} STOPPED test process pid 1 at 9.0 GB (cap 8.0 GB) in /x/da-1/Datum.Tests: dotnet\n"
        f"{recent} STOPPED test process pid 2 at 8.4 GB (cap 8.0 GB) in "
        "/Users/m/_code/duxre/datum_api-tier1-b/Datum.Tests/bin/Debug/net10.0: /opt/dotnet\n"
        f"{recent} SIGKILL pid 2: still alive 5s after SIGTERM\n"
    )
    stops = watchreport.memcap_stops(time.time() - 1800, docker_env / "memcap.log")
    assert stops == [{"local": recent, "gb": 8.4, "where": "datum_api-tier1-b/Datum.Tests"}]


def test_memcap_log_missing_is_not_an_error(tmp_path):
    assert watchreport.memcap_stops(0, tmp_path / "none.log") == []


def test_docker_on_the_wrong_context_or_down_needs_attention(store, docker_env):
    s = _gather(store, run=_down_run)
    assert "docker context dockerbox does not answer" in s["attention"]
    (docker_env / "config.json").write_text(json.dumps({"currentContext": "desktop-linux"}))
    s = _gather(store)
    assert "docker CLI is on desktop-linux, not dockerbox" in s["attention"]


def test_steward_actions_that_need_a_person_are_flagged(store):
    store.insert_action({"ts_utc": clock.utc_now(), "run_id": "r", "name": "fseventsd-restart",
                         "mode": "on", "outcome": "failed"})  # fmt: skip
    s = _gather(store)
    assert "steward fseventsd-restart: failed" in s["attention"]


def test_cli_watch_exit_code_and_json(monkeypatch):
    c = _collected()
    c.close()
    r = ap("watch", "--json", "--minutes", "5")
    data = json.loads(r.stdout)
    assert set(data) >= {"since_utc", "attention", "host", "incidents", "refusals", "docker"}
    assert r.returncode == (1 if data["attention"] else 0)


def test_cli_watch_without_a_database():
    r = ap("watch")
    assert r.returncode == 1 and "no database" in r.stderr
