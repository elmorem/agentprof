"""CLI flows: status, report, export, prune, note, config."""

from __future__ import annotations

import json
import os
import zipfile

from agentprof import paths
from agentprof.jobs import events as ev
from helpers import ap, ingest_all, wrapped


def _collect(cycles=2):
    r = ap(
        "collect",
        "--max-cycles",
        str(cycles),
        env={**os.environ, "AGENTPROF_INTERVAL_HOST": "0.3", "AGENTPROF_INTERVAL_PROC": "0.3"},
    )
    assert r.returncode == 0, r.stderr


def test_version_and_help():
    assert "agentprof" in ap("--version").stdout
    assert ap("run", "--help").returncode == 0


def test_report_without_db_fails_politely():
    r = ap("report")
    assert r.returncode == 1 and "no database" in r.stderr


def test_end_to_end_collect_status_report_export(tmp_path):
    assert wrapped(["sh", "-c", "exit 0"]).returncode == 0
    _collect()
    st = json.loads(ap("status", "--json").stdout)
    assert st["db_size_mb"] > 0 and st["spool_backlog_files"] == 0
    assert st["collector"]["cycles"] == 2
    r = ap("report", "--weekly", "--no-save")
    assert r.returncode == 0 and "# agentprof weekly report" in r.stdout
    out = tmp_path / "rep.md"
    assert ap("report", "--out", str(out)).returncode == 0 and out.read_text().startswith(
        "# agentprof daily"
    )
    zp = tmp_path / "x.zip"
    r = ap("export", "--out", str(zp))
    assert r.returncode == 0, r.stderr
    with zipfile.ZipFile(zp) as z:
        manifest = json.loads(z.read("MANIFEST.json"))
        assert manifest["redacted"] is True
        assert set(manifest["files"]) >= {
            "reports/daily.md",
            "reports/weekly.md",
            "aggregates/jobs.csv",
            "agentprof-redacted.db",
        }


def test_export_db_has_argv_columns_dropped(tmp_path):
    _collect(1)
    zp = tmp_path / "x.zip"
    assert ap("export", "--out", str(zp)).returncode == 0
    import sqlite3

    with zipfile.ZipFile(zp) as z:
        z.extract("agentprof-redacted.db", tmp_path)
    c = sqlite3.connect(tmp_path / "agentprof-redacted.db")
    job_cols = {r[1] for r in c.execute("PRAGMA table_info(job)")}
    ps_cols = {r[1] for r in c.execute("PRAGMA table_info(process_sample)")}
    assert "argv_redacted" not in job_cols and "cmdline_redacted" not in ps_cols


def test_note_and_granted_events(spool_events):
    jid = ev.new_job_id()
    r = ap("note", jid, "waiting", "for", "slot", "token=supersecretvalue")
    assert r.returncode == 0
    r = ap("note", "--event", "granted", jid)
    assert r.returncode == 0
    evs = spool_events()[jid]
    assert {e["event"] for e in evs} == {"note", "granted"}
    note = next(e for e in evs if e["event"] == "note")
    assert "supersecretvalue" not in note["detail"]["text"]


def test_note_uses_env_job_id(spool_events):
    jid = ev.new_job_id()
    r = ap("note", "-v", "hello", env={**os.environ, "AGENTPROF_JOB_ID": jid})
    assert r.returncode == 0 and r.stdout.strip() == jid


def test_note_without_job_fails():
    r = ap(
        "note",
        "hello",
        env={
            k: v
            for k, v in os.environ.items()
            if k not in ("AGENTPROF_JOB_ID", "CLAUDE_CODE_SESSION_ID")
        },
    )
    assert r.returncode == 2


def test_granted_note_from_inside_job_sets_queue_time():
    """Phase 1.5 one-liner inside a limiter: `agentprof note --event granted`."""
    r = wrapped(
        ["sh", "-c", "sleep 0.3; agentprof note --event granted; sleep 0.1"],
        env={
            **os.environ,
            "PATH": f"{os.path.dirname(ap.__globals__['AP'][0])}:{os.environ['PATH']}",
        },
    )
    assert r.returncode == 0, r.stderr
    s = ingest_all()
    wait = s.conn.execute("SELECT limiter_wait_s FROM job").fetchone()[0]
    assert 0.25 < wait < 2.0
    s.close()


def test_prune_direct_and_via_request_when_collector_holds_lock():
    _collect(1)
    r = ap("prune", "--now")
    assert r.returncode == 0 and "pruned" in r.stdout
    from agentprof import config
    from agentprof.collector import Collector

    col = Collector(config.load())
    col.acquire_lock()
    try:
        r = ap("prune", "--now")
        assert "next cycle" in r.stdout
        assert (paths.home() / "prune.request").read_text() == "now"
    finally:
        col.close()


def test_config_show_and_init():
    r = ap("config", "--init")
    assert r.returncode == 0 and paths.config_path().exists()
    r = ap("config")
    assert '"argv_level": "category"' in r.stdout


def test_gate_rejection_end_to_end():
    r = ap(
        "gate",
        "--reason",
        "concurrency",
        "--running",
        "8",
        "--limit",
        "8",
        "--session",
        "raw-session-id-123",
        "--cwd",
        "/Users/x/secret-repo",
    )
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""
    s = ingest_all()
    try:
        assert s.conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 0, (
            "a rejection is not a job"
        )
        g = s.conn.execute("SELECT * FROM gate_event").fetchone()
        assert (g["reason"], g["category"], g["running"], g["limit_value"], g["source"]) == (
            "concurrency",
            "pytest",
            8,
            8,
            "pytest-guard",
        )
        assert (
            len(g["claude_session_hash"]) == 12 and g["claude_session_hash"] != "raw-session-id-123"
        )
        s.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        blob = paths.db_path().read_bytes()
        assert b"raw-session-id-123" not in blob and b"secret-repo" not in blob
    finally:
        s.close()


def test_gate_warning_is_recorded_but_not_counted_as_a_refusal():
    assert (
        ap(
            "gate", "--reason", "other", "--source", "pytest-watchdog", "--decision", "warned"
        ).returncode
        == 0
    )
    assert ap("gate", "--reason", "other", "--decision", "bogus").returncode == 0
    s = ingest_all()
    try:
        rows = s.conn.execute("SELECT decision, source FROM gate_event").fetchall()
        assert {tuple(r) for r in rows} == {
            ("warned", "pytest-watchdog"),
            ("rejected", "pytest-guard"),
        }
        from agentprof.analysis import correlate as cx

        w = cx.Window("2000-01-01T00:00:00Z", "2100-01-01T00:00:00Z")
        assert [g["decision"] for g in cx.load_gate_events(s.conn, w)] == ["rejected"]
    finally:
        s.close()


def test_gate_never_fails_the_caller():
    r = ap(
        "gate", "--reason", "concurrency", env={**os.environ, "AGENTPROF_HOME": "/dev/null/nope"}
    )
    assert r.returncode == 0 and r.stderr == ""
    r = ap("gate", "--reason", "made-up-reason")
    assert r.returncode == 0
