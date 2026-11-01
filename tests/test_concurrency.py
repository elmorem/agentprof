"""§I.1 concurrent jobs + worktrees, §I.2 queue time, §I.4b disappearing children."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from agentprof import config
from agentprof.collector import Collector
from helpers import AP, env_with, ingest_all, make_fake_limiter, py_script, wait_for


def _collector() -> Collector:
    cfg = config.load()
    cfg.collect.docker_enabled = False
    c = Collector(cfg)
    c.open()
    return c


@pytest.mark.slow
def test_concurrent_jobs_across_worktrees(tmp_path, spool_events):
    wt = [tmp_path / "wt-a", tmp_path / "wt-b"]
    for d in wt:
        (d / ".git").mkdir(parents=True)
    procs = [subprocess.Popen([*AP, "run", "--", "sleep", "2.5"], cwd=wt[i % 2]) for i in range(8)]
    assert wait_for(
        lambda: (
            sum(1 for evs in spool_events().values() if any(e["event"] == "started" for e in evs))
            == 8
        ),
        timeout=10,
    )
    col = _collector()
    try:
        col.cycle()  # ingest + process sample while all 8 are running
        col.cycle()
    finally:
        for p in procs:
            p.wait(timeout=20)
        col.close()
    s = ingest_all()
    jobs = s.conn.execute("SELECT job_id, pgid, cwd_hash, repo_label, outcome FROM job").fetchall()
    assert len({j["job_id"] for j in jobs}) == 8
    assert len({j["cwd_hash"] for j in jobs}) == 2, "two worktrees -> two cwd hashes"
    assert {j["repo_label"] for j in jobs} == {"wt-a", "wt-b"}
    assert all(j["outcome"] == "success" for j in jobs)
    attributed = s.conn.execute(
        "SELECT ps.job_id, ps.pgid, j.pgid AS jpgid, ps.attribution FROM process_sample ps "
        "JOIN job j USING (job_id)"
    ).fetchall()
    assert {a["job_id"] for a in attributed} == {j["job_id"] for j in jobs}, "every job attributed"
    assert all(a["pgid"] == a["jpgid"] and a["attribution"] == "pgid" for a in attributed)
    # No spool cross-contamination: each job file only contains its own job id.
    for jid, evs in spool_events().items():
        assert all(e["job_id"] == jid for e in evs)
    s.close()


@pytest.mark.slow
def test_queue_time_through_fake_limiter(tmp_path):
    """Outer wrapper -> limiter (2 slots) -> inner wrapper marks `granted`."""
    limiter = make_fake_limiter(tmp_path)
    env = env_with(FAKE_LIMIT=2, FAKE_LIMIT_DIR=tmp_path / "slots")
    procs = []
    for _ in range(5):
        procs.append(
            subprocess.Popen(
                [*AP, "run", "--", str(limiter), *AP, "run", "--", "sleep", "0.8"], env=env
            )
        )
        time.sleep(0.15)  # deterministic submission order
    for p in procs:
        assert p.wait(timeout=30) == 0
    s = ingest_all()
    rows = s.conn.execute("SELECT limiter_wait_s FROM job ORDER BY requested_mono_ns").fetchall()
    waits = [r[0] for r in rows]
    assert len(waits) == 5
    assert waits[0] < 0.4 and waits[1] < 0.4, waits
    assert all(w > 0.3 for w in waits[2:]), waits
    assert waits[4] > waits[2], "later submissions wait longer"
    granted = s.conn.execute(
        "SELECT COUNT(DISTINCT job_id) FROM job_event WHERE event='granted'"
    ).fetchone()[0]
    assert granted == 5
    s.close()


@pytest.mark.slow
def test_killed_child_mid_tree(tmp_path):
    """§I.4b: kill -9 a grandchild; job still finishes with correct classification and the
    dead child's earlier samples stay attributed."""
    pidfile = tmp_path / "g.pid"
    script = py_script(
        tmp_path,
        "tree.py",
        f"""
        import subprocess, sys, time
        g = subprocess.Popen([sys.executable, "-c", "import time\\nwhile True: time.sleep(0.1)"])
        open({str(pidfile)!r}, "w").write(str(g.pid))
        rc = g.wait()
        time.sleep(0.5)
        sys.exit(3 if rc != 0 else 0)
        """,
    )
    p = subprocess.Popen([*AP, "run", "--", sys.executable, str(script)])
    assert wait_for(pidfile.exists, timeout=10)
    gpid = int(pidfile.read_text())
    col = _collector()
    try:
        col.cycle()
        import os
        import signal

        os.kill(gpid, signal.SIGKILL)
        assert p.wait(timeout=10) == 3
        col.cycle()
    finally:
        col.close()
    s = ingest_all()
    job = s.conn.execute("SELECT job_id, outcome, exit_code FROM job").fetchone()
    assert job["outcome"] == "failure" and job["exit_code"] == 3
    n = s.conn.execute(
        "SELECT COUNT(*) FROM process_sample WHERE pid=? AND job_id=?", (gpid, job["job_id"])
    ).fetchone()[0]
    assert n >= 1, "earlier samples of the killed child remain attributed"
    s.close()
