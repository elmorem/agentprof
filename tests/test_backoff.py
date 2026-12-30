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
    names = sorted(p.name for p in backoff.backoff_dir().iterdir())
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


def _gate(*args):
    return subprocess.run(
        [sys.executable, "-m", "agentprof", "gate", *args],
        capture_output=True, text=True, check=False,
    )  # fmt: skip


def test_gate_prints_backoff_only_when_asked(ap_home):
    quiet = _gate("--reason", "memory_pressure", "--session", "s9")
    assert quiet.returncode == 0 and quiet.stdout == ""
    first = _gate("--reason", "memory_pressure", "--session", "s9", "--print-backoff")
    second = _gate("--reason", "memory_pressure", "--session", "s9", "--print-backoff")
    assert first.stdout.strip() == "Wait 2 minutes before retrying."
    assert second.stdout.startswith("Wait 3 minutes before retrying.")
    cov = _gate("--reason", "coverage", "--session", "s9", "--print-backoff")
    assert cov.returncode == 0 and cov.stdout == ""
    warned = _gate("--reason", "memory_pressure", "--decision", "warned", "--print-backoff")
    assert warned.stdout == ""
