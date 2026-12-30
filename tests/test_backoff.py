from __future__ import annotations

import subprocess
import sys

from agentprof import backoff
from agentprof.redact import hash_value


def test_wait_grows_with_each_refusal_and_caps():
    waits = [backoff.wait_for(n) for n in range(1, 9)]
    assert waits == [120, 180, 300, 300, 600, 600, 600, 600]
    assert waits == sorted(waits)


def test_first_refusal_message_is_plain():
    assert backoff.message(1, 120) == "Wait 2 minutes before retrying."


def test_repeat_refusal_message_names_the_count():
    msg = backoff.message(3, 300)
    assert msg.startswith("Wait 5 minutes before retrying.")
    assert "3rd refusal in the last 15 minutes" in msg


def test_ordinals():
    assert [backoff._ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101, 111)] == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "101st", "111th",
    ]  # fmt: skip


def test_advice_escalates_per_session_and_only_counts_recent(ap_home):
    t0 = 1_000_000.0
    assert backoff.advice("memory_pressure", "s1", now=t0) == "Wait 2 minutes before retrying."
    assert backoff.advice("memory_pressure", "s1", now=t0 + 30).startswith("Wait 3 minutes")
    assert backoff.advice("concurrency", "s1", now=t0 + 60).startswith("Wait 5 minutes")
    # Another session starts from scratch.
    assert backoff.advice("memory_pressure", "s2", now=t0 + 60).startswith("Wait 2 minutes")
    # Twenty minutes later the old refusals no longer count towards the wait.
    assert backoff.advice("memory_pressure", "s1", now=t0 + 1260).startswith("Wait 2 minutes")
    # The file holds the hashed session id, never the raw one.
    names = sorted(p.name for p in backoff.backoff_dir().glob("*.json"))
    assert names == sorted([f"{hash_value('s1')}.json", f"{hash_value('s2')}.json"])


def test_no_advice_when_waiting_cannot_help(ap_home):
    assert backoff.advice("coverage", "s1") == ""
    assert backoff.advice("workers", "s1") == ""
    assert not backoff.backoff_dir().exists()


def test_no_session_gets_the_first_wait(ap_home):
    assert backoff.advice("memory_pressure", None) == "Wait 2 minutes before retrying."


def test_corrupt_state_file_is_replaced(ap_home):
    d = backoff.backoff_dir()
    d.mkdir(parents=True)
    (d / f"{hash_value('s1')}.json").write_text("not json")
    assert backoff.advice("memory_pressure", "s1", now=5.0) == "Wait 2 minutes before retrying."


def test_unwritable_state_falls_back_to_old_advice(ap_home, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(backoff, "_record", boom)
    assert backoff.advice("memory_pressure", "s1") == backoff.DEFAULT_ADVICE


def _cli(*args, env_extra=None):
    import os

    env = {**os.environ, **(env_extra or {})}
    return subprocess.run(
        [sys.executable, "-m", "agentprof", *args],
        capture_output=True, text=True, check=False, env=env,
    )  # fmt: skip


def test_backoff_command_prints_the_growing_wait(ap_home):
    first = _cli("backoff", "--reason", "memory_pressure", "--session", "s9")
    second = _cli("backoff", "--reason", "memory_pressure", "--session", "s9")
    assert first.returncode == 0 and first.stdout.strip() == "Wait 2 minutes before retrying."
    assert second.stdout.startswith("Wait 3 minutes before retrying.")
    cov = _cli("backoff", "--reason", "coverage", "--session", "s9")
    assert cov.returncode == 0 and cov.stdout == ""


def test_backoff_command_falls_back_to_the_env_session(ap_home):
    env = {"CLAUDE_CODE_SESSION_ID": "env-session"}
    _cli("backoff", "--reason", "concurrency", env_extra=env)
    again = _cli("backoff", "--reason", "concurrency", env_extra=env)
    assert again.stdout.startswith("Wait 3 minutes")


def test_gate_stays_telemetry_only(ap_home):
    out = _cli("gate", "--reason", "memory_pressure", "--session", "s9")
    assert out.returncode == 0 and out.stdout == ""
    assert not backoff.backoff_dir().exists()


def test_parallel_refusals_of_one_session_are_all_counted(ap_home):
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agentprof",
                "backoff",
                "--reason",
                "concurrency",
                "--session",
                "par",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for _ in range(6)
    ]
    for p in procs:
        p.wait(timeout=60)
    import json

    times = json.loads((backoff.backoff_dir() / f"{hash_value('par')}.json").read_text())
    assert len(times) == 6


def test_prune_removes_only_old_files(ap_home):
    import os

    backoff.advice("memory_pressure", "old", now=1000.0)
    backoff.advice("memory_pressure", "new", now=1000.0)
    d = backoff.backoff_dir()
    stray = d / ".abc.123.tmp"
    stray.write_text("[]")
    old_t = 1000.0 - backoff.KEEP_S - 60
    for p in d.iterdir():
        if p.name.startswith(hash_value("old")) or p.name == stray.name:
            os.utime(p, (old_t, old_t))
        else:
            os.utime(p, (1000.0, 1000.0))
    assert backoff.prune(now=1000.0) == 3  # old .json, old .lock, stray temp
    assert sorted(p.name for p in d.iterdir()) == sorted(
        [f"{hash_value('new')}.json", f"{hash_value('new')}.lock"]
    )


def test_prune_without_directory(ap_home):
    assert backoff.prune() == 0
