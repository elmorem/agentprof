"""contrib/pytest-watchdog: finds a session's pytest runs and stops only a runaway one."""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "contrib" / "pytest-watchdog"
GIB = 1024**3


def load():
    spec = importlib.util.spec_from_file_location("pytest_watchdog", ROOT / "pytest-watchdog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wd = load()


class FakeTable:
    def __init__(self, procs):
        # pid -> (ppid, argv, footprint_gb)
        self.procs = dict(procs)

    def all_pids(self):
        return list(self.procs)

    def name(self, pid):
        return os.path.basename(self.procs[pid][1].split()[0]) if pid in self.procs else ""

    def children(self, pid):
        return [p for p, (pp, _a, _f) in self.procs.items() if pp == pid]

    def footprint(self, pid):
        return int(self.procs[pid][2] * GIB) if pid in self.procs else 0

    def argv(self, pid):
        return self.procs[pid][1].split() if pid in self.procs else None

    def alive(self, pid):
        return pid in self.procs


def session(run_a_gb=(1, 1, 1), run_b_gb=(0.5,)):
    """claude(100) -> zsh(110) -> pytest A(200) -> 2 workers; zsh(120) -> pytest B(300)."""
    return {
        100: (1, "claude", 0.7),
        110: (100, "/bin/zsh -c pytest tests/unit -n 2", 0.01),
        200: (110, "/usr/bin/Python -m pytest tests/unit -n 2", run_a_gb[0]),
        201: (
            200,
            "/usr/bin/Python -u -c import sys;exec(eval(sys.stdin.readline()))",
            run_a_gb[1],
        ),
        202: (
            200,
            "/usr/bin/Python -u -c import sys;exec(eval(sys.stdin.readline()))",
            run_a_gb[2],
        ),
        # Claude Code's per-command shell has the command text in its argv: never a run.
        120: (100, "/bin/zsh -c source snap; eval '.venv/bin/pytest tests/x.py' ", 0.01),
        300: (120, "/repo/.venv/bin/python /repo/.venv/bin/pytest tests/x.py", run_b_gb[0]),
        400: (100, "node mcp-server.js", 2.0),  # not a test run: never touched
        500: (1, "/usr/bin/Python -m pytest elsewhere", 40),  # another session: not ours
    }


def test_finds_only_this_sessions_runs_with_their_trees():
    runs = wd.pytest_runs(FakeTable(session()), 100, {})
    assert set(runs) == {200, 300}
    assert sorted(runs[200]) == [200, 201, 202] and runs[300] == [300]


def test_nested_pytest_belongs_to_the_outer_run_and_wrapper_is_excluded():
    procs = session()
    procs[203] = (201, "/usr/bin/Python -m pytest inner", 0.1)
    procs[130] = (100, "/usr/bin/Python /x/agentprof run -- pytest -q", 0.05)
    runs = wd.pytest_runs(FakeTable(procs), 100, {})
    assert set(runs) == {200, 300} and 203 in runs[200]


def test_warns_then_stops_only_the_runaway_run():
    table = FakeTable(session(run_a_gb=(3, 3, 3)))
    dog = wd.Watchdog(table, 100, max_gb=12, warn_gb=8, grace=0.5)
    sent = []
    assert dog.step(kill=lambda p, s: sent.append((p, s)), sleep=lambda _s: None) == 2
    assert sent == [] and len(dog.notes) == 1 and "warning" in dog.notes[0]
    assert dog.events == [("warned", 200, 9 * GIB, 8.0)], "a warning is recorded too"
    dog.events.clear()
    assert dog.step(kill=lambda p, s: sent.append((p, s)), sleep=lambda _s: None) == 2
    assert len(dog.notes) == 1, "warned once per run"

    table.procs[201] = (200, table.procs[201][1], 6.5)  # the leak keeps growing: 12.5 GB
    dog.step(kill=lambda p, s: sent.append((p, s)), sleep=lambda _s: None)
    assert {p for p, s in sent if s == signal.SIGTERM} == {200, 201, 202}
    assert {p for p, s in sent if s == signal.SIGKILL} == {200, 201, 202}
    assert all(p not in (300, 400, 500, 100, 110) for p, _s in sent)
    assert "STOPPED" in dog.notes[-1] and "12.5 GB" in dog.notes[-1]
    assert dog.events == [("rejected", 200, int(12.5 * GIB), 12.0)]

    sent.clear()
    dog.step(kill=lambda p, s: sent.append((p, s)), sleep=lambda _s: None)
    assert sent == [], "a run is stopped once"


def test_record_sends_decision_and_limit(monkeypatch):
    calls = []
    monkeypatch.setattr(wd.subprocess, "run", lambda argv, **_kw: calls.append(argv))
    events = [("warned", 200, int(4.5 * GIB), 4.0), ("rejected", 200, int(9.2 * GIB), 8.0)]
    wd.record(events)
    assert events == [], "sent events are cleared"
    got = [
        (c[c.index("--decision") + 1], c[c.index("--running") + 1], c[c.index("--limit") + 1])
        for c in calls
    ]
    assert got == [("warned", "4", "4"), ("rejected", "9", "8")]
    assert all(c[c.index("--source") + 1] == "pytest-watchdog" for c in calls)


def test_machine_total_sums_every_sessions_runs_once():
    procs = session(run_a_gb=(1, 2, 3), run_b_gb=(0.5,))
    procs[203] = (201, "/usr/bin/Python -m pytest inner", 0.25)  # nested: part of run 200
    procs[130] = (100, "/usr/bin/Python /x/agentprof run -- pytest -q", 0.05)  # wrapper
    procs[600] = (1, "/bin/zsh -c pytest tests -n 2", 0.01)  # a shell, never a run
    runs = wd.machine_runs(FakeTable(procs))
    assert set(runs) == {200, 300, 500}, "all sessions' runs, outer runs only"
    assert sorted(runs[200]) == [200, 201, 202, 203]
    # 1 + 2 + 3 + 0.25 (run 200) + 0.5 (run 300) + 40 (run 500 of another session)
    assert wd.machine_total(FakeTable(procs)) == int(46.75 * GIB)
    assert wd.machine_total(FakeTable({100: (1, "claude", 0.7)})) == 0


def test_default_limits():
    import inspect

    src = inspect.getsource(wd.main)
    assert '"PYTEST_WATCHDOG_MAX_GB", 8' in src and '"PYTEST_WATCHDOG_WARN_GB", 4' in src


@pytest.mark.skipif(sys.platform != "darwin", reason="uses macOS libproc")
def test_machine_total_cli_on_the_real_process_table(tmp_path):
    (tmp_path / "fakebin").mkdir()
    hog = tmp_path / "fakebin" / "pytest"  # argv ".../fakebin/pytest" reads as a pytest run
    hog.write_text("b = bytearray(b'\\x01') * (200 * 1024 * 1024)\nimport time\ntime.sleep(30)\n")
    run = subprocess.Popen([sys.executable, str(hog)])
    try:
        deadline = time.time() + 10
        total = 0
        while time.time() < deadline and total < 200 * 1024**2:
            out = subprocess.run(
                ["/usr/bin/python3", str(ROOT / "pytest-watchdog.py"), "--machine-total"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            total = int(out)
            time.sleep(0.2)
        assert total >= 200 * 1024**2, "the fake run's footprint is counted"
    finally:
        run.kill()
        run.wait()


def test_short_strips_interpreter_paths():
    cmd = "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 -m pytest tests/unit"
    assert wd.short(cmd) == "python3.12 -m pytest tests/unit"


@pytest.mark.skipif(sys.platform != "darwin", reason="uses macOS libproc")
def test_real_runaway_is_stopped_and_explained(tmp_path):
    """End to end on the real process table with tiny limits (0.5 GB): a fake pytest grows
    steadily; the watchdog (on macOS's /usr/bin/python3) stops it and leaves a note."""
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    hog = fakebin / "pytest"
    hog.write_text(
        "import time\nchunks = []\n"
        "for _ in range(40):\n"
        "    chunks.append(bytearray(b'\\x01') * (64 * 1024 * 1024))\n"
        "    time.sleep(0.15)\n"
        "time.sleep(30)\n"
    )
    anchor = subprocess.Popen(
        ["/bin/bash", "-c", f"{sys.executable} {hog} & wait"], start_new_session=True
    )
    env = {**os.environ, "HOME": str(tmp_path)}
    dog = subprocess.Popen(
        [
            "/usr/bin/python3",
            str(ROOT / "pytest-watchdog.py"),
            "--anchor",
            str(anchor.pid),
            "--max-gb",
            "0.5",
            "--warn-gb",
            "0.25",
            "--interval",
            "0.3",
            "--grace",
            "1",
            "--idle",
            "1",
        ],
        env=env,
    )
    try:
        rc = anchor.wait(timeout=30)
        notes = tmp_path / ".claude/hooks/state/pytest-watchdog" / f"notes-{anchor.pid}.txt"
        deadline = time.time() + 5
        while not notes.exists() and time.time() < deadline:
            time.sleep(0.1)
        while "STOPPED" not in notes.read_text() and time.time() < deadline + 5:
            time.sleep(0.1)
        text = notes.read_text()
        assert "warning" in text and "STOPPED" in text
        assert rc == 0, "the shell itself is never signalled; only the test run"
        assert dog.wait(timeout=10) == 0, "watchdog exits once its session is gone"
    finally:
        for p in (anchor, dog):
            if p.poll() is None:
                os.killpg(anchor.pid, signal.SIGKILL) if p is anchor else p.kill()


@pytest.mark.skipif(sys.platform != "darwin", reason="hook targets macOS")
def test_notify_hook_delivers_and_clears_notes(tmp_path):
    """Run the notify hook as a child of a process named like Claude Code."""
    state = tmp_path / ".claude/hooks/state/pytest-watchdog"
    state.mkdir(parents=True)
    fake_claude = tmp_path / "2.1.999"
    os.symlink("/bin/bash", fake_claude)
    script = ROOT / "pytest-watchdog-notify.sh"
    parent = subprocess.Popen(
        [str(fake_claude), "-c", f"echo $$ > {tmp_path}/pid; read _; {script}; echo rc=$?"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "HOME": str(tmp_path)},
        text=True,
    )
    deadline = time.time() + 5
    while not (tmp_path / "pid").exists() and time.time() < deadline:
        time.sleep(0.05)
    pid = (tmp_path / "pid").read_text().strip()
    (state / f"notes-{pid}.txt").write_text("pytest-watchdog STOPPED your test run\n")
    out, err = parent.communicate("\n", timeout=10)
    assert "rc=2" in out and "STOPPED" in err
    assert not (state / f"notes-{pid}.txt").exists()
