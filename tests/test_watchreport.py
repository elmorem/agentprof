"""Machine health: `agentprof watch` and the collector's health findings and banners."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from datetime import datetime

import pytest

from agentprof import clock, config, paths, watchreport
from agentprof.collector import Collector
from agentprof.store import Store
from helpers import ap

GIB = 1024**3


def _ok_run(argv, *, timeout):
    return subprocess.CompletedProcess(argv, 0, "28.0\n", "")


def _down_run(argv, *, timeout):
    return subprocess.CompletedProcess(argv, 1, "", "Cannot connect")


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch, write_config):
    (tmp_path / "config.json").write_text(json.dumps({"currentContext": "dockerbox"}))
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.setattr(watchreport.procenv, "which", lambda tool: "/usr/local/bin/docker")
    monkeypatch.setattr(watchreport.os, "cpu_count", lambda: 10_000)  # never flag real load
    write_config(f'[health]\nmemcap_log = "{tmp_path / "memcap.log"}"\n')
    return tmp_path


def _keys(found) -> set[str]:
    return {f.key if hasattr(f, "key") else f["key"] for f in found}


_SEQ = iter(range(1, 10**9))


def _host(store, ts: str, level: int, *, swap_gb=1.0, comp_gb=1.0, load5=1.0):
    store.conn.execute(
        "INSERT INTO host_sample (host_id, boot_id, seq, ts_utc, mono_ns, os_pressure_level, "
        "load1, load5, swap_used_u64, compressor_bytes_u64) VALUES ('h', 1, ?, ?, 0, ?, ?, ?, ?, ?)",
        (next(_SEQ), ts, level, load5, load5, int(swap_gb * GIB), int(comp_gb * GIB)),
    )


def _assess(store, status=None, minutes=30):
    return watchreport.assess(config.load(), store, status or {}, time.time() - minutes * 60)


@pytest.fixture
def host_store(store):
    return store


# ------------------------------------------------------------------------------------ assess
def test_no_samples_means_the_collector_is_not_running(store):
    _, found = _assess(store)
    assert "collector.no_samples" in _keys(found)


def test_an_ongoing_pressure_spell_is_flagged_while_it_lasts(host_store):
    now = time.time()
    for i in range(240, -1, -1):  # 20 minutes at warning, one sample every 5 s
        _host(host_store, clock.utc_from_epoch(now - i * 5), 2)
    details, found = _assess(host_store)
    assert details["host"]["pressure_spell_min"] == pytest.approx(20, abs=0.2)
    assert "pressure.ongoing" in _keys(found)


def test_a_short_dip_does_not_end_a_spell_but_a_gap_or_a_minute_does(host_store):
    assert watchreport.ongoing_spell_minutes(host_store.conn) == 0.0
    now = time.time()
    rows = [(now - i * 5, 2) for i in range(120, 60, -1)]  # 5 min warning
    rows += [(now - i * 5, 1) for i in range(60, 55, -1)]  # 25 s normal
    rows += [(now - i * 5, 2) for i in range(55, -1, -1)]  # warning to now
    for t, lvl in rows:
        _host(host_store, clock.utc_from_epoch(t), lvl)
    assert watchreport.ongoing_spell_minutes(host_store.conn) == pytest.approx(10, abs=0.2)
    _host(host_store, clock.utc_from_epoch(now + 200), 2)  # after a 200 s gap
    assert watchreport.ongoing_spell_minutes(host_store.conn) == 0.0


def test_swap_compressed_load_and_stale_samples(host_store, write_config, env):
    write_config(f'[health]\nswap_gb = 10\ncompressed_gb = 20\nmemcap_log = "{env / "m.log"}"\n')
    _host(host_store, clock.utc_from_epoch(time.time() - 600), 1, swap_gb=12, comp_gb=25)
    _, found = _assess(host_store)
    assert {"swap.high", "compressed.high", "collector.stale"} <= _keys(found)


def test_incidents_runaways_refusals_and_repeat_sessions(store):
    now = clock.utc_now()
    old = clock.utc_from_epoch(time.time() - 7200)
    store.conn.execute(
        "INSERT INTO pressure_incident (host_id, start_ts, end_ts, duration_s, span_s, max_level, "
        "critical_s, pattern) VALUES ('h', ?, ?, 1200, 1200, 4, 30, 'runaway-spike')",
        (now, now),
    )
    store.conn.execute(  # flagged two hours ago, still running: counts
        "INSERT INTO runaway (host_id, root_pid, root_ctime_ns, name, kind, first_seen_ts, "
        "flagged_ts, peak_ts, last_seen_ts, peak_footprint_u64, source) "
        "VALUES ('h', 104, 1, 'fseventsd', 'spike', ?, ?, ?, ?, ?, 'live')",
        (old, old, now, now, 35 * GIB),
    )
    for i in range(12):
        store.conn.execute(
            "INSERT INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, reason, "
            "category, claude_session_hash, source) VALUES (?, 'h', ?, 0, 'rejected', "
            "'memory_pressure', 'pytest', 'abcdef123456', 'pytest-guard')",
            (f"a{i}", now),
        )
    details, found = _assess(store)
    assert {"pressure.incident", "pressure.incident_critical", "runaway.fseventsd",
            "guards.repeat"} <= _keys(found)  # fmt: skip
    assert details["runaways"] == [{"name": "fseventsd", "kind": "spike", "label": None,
                                    "peak_gb": 35.0}]  # fmt: skip
    msg = next(f.message for f in found if f.key == "guards.repeat")
    assert msg == "sessions refused over and over: abcdef12 12x"
    _, found = _assess(store, minutes=1440)  # the per-session limit scales with the window
    assert "guards.repeat" not in _keys(found)


def test_repeat_refused_session_is_named_only_for_watch(store):
    import json
    import os
    from pathlib import Path

    from agentprof.redact import hash_value

    sid = "0265dd35-71cc-4675-aa2c-1489904a2d1f"
    d = Path(os.environ["AGENTPROF_CLAUDE_PROJECTS"]) / "-Users-x-dash-agents"
    d.mkdir()
    (d / f"{sid}.jsonl").write_text(
        json.dumps({"cwd": "/w/dash-agents-dm-3a-8821"}) + "\n"
        + json.dumps({"aiTitle": "DM-3a runtime"}) + "\n"
    )  # fmt: skip
    now = clock.utc_now()
    for i in range(12):
        store.conn.execute(
            "INSERT INTO gate_event (attempt_id, host_id, ts_utc, mono_ns, decision, reason, "
            "category, claude_session_hash, source) VALUES (?, 'h', ?, 0, 'rejected', "
            "'memory_pressure', 'pytest', ?, 'pytest-guard')",
            (f"b{i}", now, hash_value(sid)),
        )
    short = hash_value(sid)[:8]
    # assess (the collector: logged, banners, export) keeps the hash only.
    details, found = _assess(store)
    msg = next(f.message for f in found if f.key == "guards.repeat")
    assert msg == f"sessions refused over and over: {short} 12x"
    assert details["repeat_refused_sessions"] == [{"session": short, "n": 12}]
    # `watch` names it on screen.
    named = watchreport._name_refused_sessions(details, found)
    msg = next(f.message for f in named if f.key == "guards.repeat")
    assert msg == "sessions refused over and over: DM-3a runtime (dash-agents-dm-3a-8821) 12x"
    assert details["repeat_refused_sessions"] == [
        {"session": short, "n": 12, "title": "DM-3a runtime", "folder": "dash-agents-dm-3a-8821"}
    ]


def test_naming_leaves_findings_alone_when_nothing_matches(store):
    details = {"repeat_refused_sessions": [{"session": "abcdef12", "n": 9}]}
    found = [watchreport.Finding("guards.repeat", "sessions refused over and over: abcdef12 9x")]
    assert watchreport._name_refused_sessions(details, found) == found
    assert watchreport._name_refused_sessions({}, found) == found


def test_status_file_findings_daemon_disk_settings_and_docker(store):
    status = {
        "watch": {"fseventsd": {"gb": 12.0, "over": True, "warn_gb": 3.0}, "x": None},
        "disk": {"free_gb": 40.0, "level": "clean"},
        "settings": {"error": "bad toml"},
        "steward": {
            "docker_context": {"mode": "dry-run", "current": "desktop-linux", "want": "dockerbox"}
        },
    }
    _, found = _assess(store, status)
    assert {"daemon.fseventsd", "disk.clean", "settings.error", "docker.context"} <= _keys(found)


def test_docker_is_not_checked_when_the_steward_leaves_it_alone(store, write_config, env):
    write_config('[steward.docker_context]\nmode = "off"\n'
                 f'[health]\nmemcap_log = "{env / "m.log"}"\n')  # fmt: skip
    status = {"steward": {"docker_context": {"mode": "off"}}}
    _, found = _assess(store, status)
    assert not any(k.startswith("docker.") for k in _keys(found))
    slow, found = watchreport.probe(config.load(), 0, run=_down_run)
    assert "docker" not in slow and found == []


def test_an_old_database_without_the_newer_tables(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE host_sample (id INTEGER PRIMARY KEY, ts_utc TEXT, "
                 "os_pressure_level INTEGER, load1 REAL, load5 REAL, swap_used_u64 INTEGER, "
                 "compressor_bytes_u64 INTEGER)")  # fmt: skip
    conn.commit()
    conn.close()
    store = Store.open_readonly(tmp_path / "old.db")
    try:
        details, found = _assess(store)
        assert "collector.no_samples" in _keys(found) and "incidents" not in details
    finally:
        store.close()


def test_steward_actions_that_need_a_person_are_flagged(store):
    store.insert_action({"ts_utc": clock.utc_now(), "run_id": "r", "name": "fseventsd-restart",
                         "mode": "on", "outcome": "failed"})  # fmt: skip
    _, found = _assess(store)
    assert "steward.fseventsd-restart" in _keys(found)


# ------------------------------------------------------------------------------------ probe
def test_memcap_stops_are_read_in_local_time(env):
    recent = datetime.fromtimestamp(time.time() - 60).strftime("%Y-%m-%dT%H:%M:%S")
    old = datetime.fromtimestamp(time.time() - 7200).strftime("%Y-%m-%dT%H:%M:%S")
    log = env / "memcap.log"
    log.write_text(
        f"{old} STOPPED test process pid 1 at 9.0 GB (cap 8.0 GB) in /x/da-1/Datum.Tests: dotnet\n"
        f"{recent} STOPPED test process pid 2 at 8.4 GB (cap 8.0 GB) in "
        "/Users/m/_code/duxre/datum_api-tier1-b/Datum.Tests/bin/Debug/net10.0: /opt/dotnet\n"
        f"{recent} STOPPED test process pid 3 at 9.1 GB (cap 8.0 GB) in /x/my repo/Tests: pytest\n"
        f"{recent} SIGKILL pid 2: still alive 5s after SIGTERM\n"
    )
    stops = watchreport.memcap_stops(time.time() - 1800, log)
    assert stops == [
        {"local": recent, "gb": 8.4, "where": "datum_api-tier1-b/Datum.Tests"},
        {"local": recent, "gb": 9.1, "where": "my repo/Tests"},
    ]
    assert watchreport.memcap_stops(0, env / "none.log") == []
    slow, found = watchreport.probe(config.load(), time.time() - 1800, run=_ok_run)
    assert len(slow["memcap_stops"]) == 2 and "memcap.stops" in _keys(found)


def test_probe_docker_down_or_on_the_wrong_context(env):
    slow, found = watchreport.probe(config.load(), 0, run=_down_run)
    assert slow["docker"]["answers"] is False and "docker.down" in _keys(found)
    (env / "config.json").write_text(json.dumps({"currentContext": "desktop-linux"}))
    _, found = watchreport.probe(config.load(), 0, run=_ok_run)
    assert "docker.context" in _keys(found)


def test_gather_flags_a_dead_collector_and_odd_status_files(store, monkeypatch):
    paths.status_file().write_text(json.dumps({"pid": 999_999_999}))
    s = watchreport.gather(config.load(), store, time.time() - 1800, run=_ok_run)
    assert "collector.down" in _keys(s["attention"]) and s["format"] == 1
    for bad in ("null", "[1, 2]", "{not json"):
        paths.status_file().write_text(bad)
        assert watchreport.read_status() == {}
    paths.status_file().write_text("null")
    watchreport.gather(config.load(), store, time.time() - 1800, run=_ok_run)  # no crash


def test_render_survives_missing_values():
    s = {"since_utc": "2026-12-18T00:00:00Z", "attention": [],
         "host": {"pressure_level": None, "load1": None, "swap_gb": None,
                  "compressed_gb": None, "cpus": 18},
         "daemons": {"fseventsd": {"gb": None, "over": False}}}  # fmt: skip
    out = watchreport.render(s)
    assert "memory: unknown" in out and "load ? on 18 CPUs" in out


# ------------------------------------------------------------------------------------ collector
def _collector():
    cfg = config.load()
    cfg.collect.docker_enabled = False
    c = Collector(cfg)
    c.open()
    sent: list = []
    c.health_notify_fn = lambda t, m: sent.append((t, m))
    return c, sent


def test_collector_announces_a_new_finding_once_and_logs_when_it_clears(monkeypatch):
    c, sent = _collector()
    findings = [watchreport.Finding("daemon.fseventsd", "fseventsd 12 GB, over its 3 GB line")]
    monkeypatch.setattr(watchreport, "assess", lambda *a, **k: ({}, list(findings)))
    try:
        c.cycles = 11
        c.cycle()  # cycle 12: assessed
        assert sent == [("agentprof: needs attention", "fseventsd 12 GB, over its 3 GB line")]
        status = json.loads(paths.status_file().read_text())
        assert status["attention"] == [{"key": "daemon.fseventsd",
                                        "message": "fseventsd 12 GB, over its 3 GB line"}]  # fmt: skip
        assert "attention: fseventsd 12 GB" in ap("status").stdout
        c.cycles = 23
        c.cycle()  # still there: no second banner
        assert len(sent) == 1
        findings.clear()
        c.cycles = 35
        c.cycle()
        assert c.health_findings == []
        findings.append(watchreport.Finding("daemon.fseventsd", "fseventsd 12 GB again"))
        c.cycles = 47
        c.cycle()  # back within an hour: logged, no banner
        assert len(sent) == 1
        log = [r[0] for r in c.store.conn.execute(
            "SELECT message FROM collector_log WHERE component='health' ORDER BY id")]  # fmt: skip
        assert log == ["finding", "cleared", "finding"]
    finally:
        c.close()


def test_collector_health_banners_can_be_switched_off(monkeypatch, write_config, env):
    write_config(f'[health]\nbanners = false\nmemcap_log = "{env / "m.log"}"\n')
    c, sent = _collector()
    monkeypatch.setattr(watchreport, "assess",
                        lambda *a, **k: ({}, [watchreport.Finding("x", "y")]))  # fmt: skip
    try:
        c.cycles = 11
        c.cycle()
        assert sent == [] and c.health_findings == [{"key": "x", "message": "y"}]
    finally:
        c.close()


def test_a_failing_health_check_never_costs_the_cycle(monkeypatch):
    c, _ = _collector()
    monkeypatch.setattr(watchreport, "assess", lambda *a, **k: 1 / 0)
    try:
        c.cycles = 11
        c.cycle()
        assert c.cycles == 12 and c.last_sample_utc is not None
    finally:
        c.close()


# ------------------------------------------------------------------------------------ cli
def test_cli_watch_exit_codes_and_json():
    c, _ = _collector()
    c.cycle()
    c.close()
    r = ap("watch", "--json", "--minutes", "5")
    data = json.loads(r.stdout)
    assert set(data) >= {"since_utc", "attention", "host", "format", "collector"}
    assert r.returncode == (1 if data["attention"] else 0)
    assert ap("watch", "--minutes", "0").returncode == 2


def test_cli_watch_without_a_database_is_an_error_not_a_finding():
    r = ap("watch")
    assert r.returncode == 2 and "no database" in r.stderr
