"""§I.6 Collector failure without breaking development; §H.6 crash-loop guard."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from agentprof import config, paths
from agentprof.collector import AlreadyRunning, Collector, record_start_and_check, run_collector
from helpers import AP, ingest_all, wait_for, wrapped


def test_wrapper_works_without_collector_and_spool_accumulates(spool_events):
    for _ in range(3):
        assert wrapped(["sh", "-c", "exit 0"]).returncode == 0
    assert len(spool_events()) == 3
    assert not paths.db_path().exists(), "wrapper never writes SQLite"


@pytest.mark.slow
def test_kill_daemon_mid_job(tmp_path):
    env = {**os.environ, "AGENTPROF_INTERVAL_HOST": "0.5", "AGENTPROF_INTERVAL_PROC": "0.5"}
    daemon = subprocess.Popen(
        [sys.executable, "-m", "agentprof", "collect"], env=env, stdout=subprocess.DEVNULL
    )
    assert wait_for(paths.status_file().exists, timeout=15)
    job = subprocess.Popen(
        [*AP, "run", "--", "sh", "-c", "sleep 1.5; echo done; exit 7"],
        stdout=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.5)
    daemon.send_signal(signal.SIGKILL)
    daemon.wait()
    out, _ = job.communicate(timeout=15)
    assert job.returncode == 7 and out.strip() == "done"
    s = ingest_all()  # ingestion resumes on next start
    assert s.conn.execute("SELECT outcome, exit_code FROM job").fetchone()[:] == ("failure", 7)
    s.close()


def test_corrupt_db_recovered_and_jobs_rebuilt_from_spool():
    assert wrapped(["sh", "-c", "exit 0"]).returncode == 0
    s = ingest_all()  # ingests and archives the spool file
    s.close()
    db = paths.db_path()
    wal = db.with_name(db.name + "-wal")
    if wal.exists():
        wal.write_bytes(b"\x00" * 10)  # truncated WAL
    with open(db, "r+b") as fh:
        fh.seek(0)
        fh.write(b"garbage" * 200)
    col = Collector(config.load())
    col.open()
    try:
        assert col.store.integrity_ok()
        assert col.store.conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 1, (
            "rebuilt from archived spool"
        )
        msgs = [r[0] for r in col.store.conn.execute("SELECT message FROM collector_log")]
        assert any("corrupt" in m for m in msgs)
    finally:
        col.close()
    # The wrapper is unaffected throughout.
    assert wrapped(["sh", "-c", "exit 5"]).returncode == 5


def test_readonly_spool_dir_does_not_break_wrapper(ap_home):
    spool = ap_home / "spool"
    spool.mkdir()
    spool.chmod(0o500)
    try:
        r = wrapped(["sh", "-c", "echo still-runs; exit 4"])
        assert r.returncode == 4 and r.stdout.strip() == "still-runs"
        assert r.stderr == "", "telemetry failure is silent without AGENTPROF_DEBUG"
    finally:
        spool.chmod(0o700)


def test_unwritable_home_does_not_break_wrapper(tmp_path):
    r = wrapped(["sh", "-c", "exit 0"], env={**os.environ, "AGENTPROF_HOME": "/dev/null/nope"})
    assert r.returncode == 0


def test_single_writer_lock():
    a = Collector(config.load())
    a.acquire_lock()
    b = Collector(config.load())
    with pytest.raises(AlreadyRunning):
        b.acquire_lock()
    a.close()


def test_crash_loop_disables_collector():
    now = time.time()
    for i in range(4):
        assert record_start_and_check(now + i) is False
    assert record_start_and_check(now + 5) is True
    assert run_collector(config.load(), max_cycles=1) == 0
    assert paths.disabled_marker().exists()
    assert not paths.db_path().exists(), "disabled collector does not run"


def test_status_reports_disabled():
    paths.disabled_marker().write_text("x")
    r = subprocess.run([*AP, "status"], capture_output=True, text=True)
    assert "disabled" in r.stdout
