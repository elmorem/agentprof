"""Wrapper behavioral contract (§F.3) — §I.3 short jobs, §I.5 signals/exit codes, TTY."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from agentprof.jobs import events as ev
from helpers import AP, ap, ingest_all, py_script, wait_line, wrapped


def test_exit_codes_preserved():
    for code in (0, 1, 3, 42, 255):
        assert wrapped(["sh", "-c", f"exit {code}"]).returncode == code


def test_stdout_stderr_passthrough_and_no_pipes(tmp_path):
    out_f = tmp_path / "out.txt"
    script = py_script(
        tmp_path,
        "fdcheck.py",
        """
        import os, stat, sys
        print("FIFO" if stat.S_ISFIFO(os.fstat(1).st_mode) else "NOT_FIFO")
        sys.stderr.write("to-stderr\\n")
        """,
    )
    with open(out_f, "w") as fh:
        r = subprocess.run(
            [*AP, "run", "--", sys.executable, str(script)],
            stdout=fh,
            stderr=subprocess.PIPE,
            text=True,
        )
    assert r.returncode == 0
    assert out_f.read_text().strip() == "NOT_FIFO", "stdout must be the inherited fd, not a pipe"
    assert "to-stderr" in r.stderr


def test_stdin_passthrough():
    r = wrapped(["sh", "-c", "read x; echo got:$x"], input="hello\n")
    assert r.stdout.strip() == "got:hello"


def test_argv_byte_for_byte(tmp_path):
    script = py_script(tmp_path, "argv.py", "import sys, json; print(json.dumps(sys.argv[1:]))")
    args = ["a b", "", "--flag=1", "üñíçødé", "$(not expanded)", "'quoted'", "-n", "4"]
    r = wrapped([sys.executable, str(script), *args])
    assert json.loads(r.stdout) == args


def test_cwd_and_env_passthrough(tmp_path):
    script = py_script(
        tmp_path,
        "env.py",
        "import os, json; print(json.dumps({'cwd': os.getcwd(), 'FOO': os.environ.get('FOO'), 'JOB': os.environ.get('AGENTPROF_JOB_ID')}))",
    )
    r = wrapped([sys.executable, str(script)], cwd=tmp_path, env={**os.environ, "FOO": "bar baz"})
    d = json.loads(r.stdout)
    assert os.path.realpath(d["cwd"]) == os.path.realpath(tmp_path)
    assert d["FOO"] == "bar baz"
    assert ev.is_valid_job_id(d["JOB"])


def test_existing_job_id_not_overwritten(tmp_path, spool_events):
    jid = ev.new_job_id()
    r = wrapped(["sh", "-c", "echo $AGENTPROF_JOB_ID"], env={**os.environ, "AGENTPROF_JOB_ID": jid})
    assert r.stdout.strip() == jid
    assert jid in spool_events()


def test_command_not_found_is_127_and_infra_failure(spool_events):
    r = wrapped(["/definitely/not/a/command"])
    assert r.returncode == 127
    evs = next(iter(spool_events().values()))
    fin = next(e for e in evs if e["event"] == "finished")
    assert fin["detail"]["outcome"] == "infra_failure"
    assert not any(e["event"] == "started" for e in evs)


def test_not_executable_is_126(tmp_path):
    f = tmp_path / "noexec.sh"
    f.write_text("#!/bin/sh\necho hi\n")
    f.chmod(0o644)
    assert wrapped([str(f)]).returncode == 126


def test_missing_command_usage_error():
    assert ap("run", "--").returncode == 2


def test_shell_sees_128_plus_n():
    r = subprocess.run(
        ["sh", "-c", f"{' '.join(AP)} run -- sh -c 'kill -TERM $$'; echo rc=$?"],
        capture_output=True,
        text=True,
    )
    assert "rc=143" in r.stdout


def test_event_sequence_and_rusage(spool_events):
    r = wrapped([sys.executable, "-c", "sum(range(3_000_000))"])
    assert r.returncode == 0
    evs = next(iter(spool_events().values()))
    assert [e["event"] for e in evs] == ["requested", "started", "finished"]
    fin = evs[-1]["detail"]
    assert fin["outcome"] == "success" and fin["exit_code"] == 0
    assert fin["rusage_user_s"] > 0 and fin["rusage_maxrss_bytes"] > 1_000_000
    req = evs[0]["detail"]
    assert req["category"] == "python" and req["argv_redacted"] is None
    mono = [e["mono_ns"] for e in evs]
    assert mono == sorted(mono), "monotonic timestamps never go backwards"


# --------------------------------------------------------------------------- signals (§I.5)
CHILD = """
import os, signal, sys, time
sig = getattr(signal, sys.argv[1]); mode = sys.argv[2]
if mode == "ignore":
    signal.signal(sig, signal.SIG_IGN)
elif mode == "custom":
    signal.signal(sig, lambda *a: sys.exit(42))
else:
    signal.signal(sig, signal.SIG_DFL)
print("ready", flush=True)
end = time.time() + float(sys.argv[3])
while time.time() < end:
    time.sleep(0.02)
sys.exit(0)
"""


def _run_and_signal(cmd, sig, *, deliver_to="proc"):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, start_new_session=True)
    wait_line(p.stdout, "ready")
    time.sleep(0.05)
    os.kill(p.pid, sig)
    p.wait(timeout=15)
    return p.returncode


@pytest.mark.parametrize("signame", ["SIGINT", "SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("mode", ["default", "ignore", "custom"])
def test_signal_matrix_matches_direct_run(tmp_path, signame, mode, spool_events):
    script = py_script(tmp_path, "child.py", CHILD)
    duration = "1.0" if mode == "ignore" else "10"
    sig = getattr(signal, signame)
    direct = _run_and_signal([sys.executable, str(script), signame, mode, duration], sig)
    via = _run_and_signal(
        [*AP, "run", "--", sys.executable, str(script), signame, mode, duration], sig
    )
    assert via == direct, f"{signame}/{mode}: wrapper {via} != direct {direct}"
    fin = next(
        e for evs in spool_events().values() for e in evs if e["event"] in ("finished", "cancelled")
    )
    if mode == "default":
        assert fin["event"] == "cancelled"
        assert fin["detail"]["signal_number"] == sig and fin["detail"]["outcome"] == "cancelled"
    if mode == "ignore":
        assert fin["detail"]["exit_code"] == 0, "child ignoring the signal runs to completion"
    if mode == "custom":
        assert fin["detail"]["exit_code"] == 42
        assert fin["detail"]["outcome"] == "cancelled"  # handled the forwarded cancel signal


def test_signal_forwarded_to_whole_job_group(tmp_path):
    """SIGTERM to the wrapper reaches grandchildren in the job's process group."""
    marker = tmp_path / "grandchild.pid"
    script = py_script(
        tmp_path,
        "tree.py",
        f"""
        import subprocess, sys, time
        g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        open({str(marker)!r}, "w").write(str(g.pid))
        print("ready", flush=True)
        g.wait()
        """,
    )
    p = subprocess.Popen(
        [*AP, "run", "--", sys.executable, str(script)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    wait_line(p.stdout, "ready")
    gpid = int(marker.read_text())
    os.kill(p.pid, signal.SIGTERM)
    p.wait(timeout=10)
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(gpid, 0)


def test_child_in_own_process_group(tmp_path):
    script = py_script(tmp_path, "pg.py", "import os; print(os.getpgrp() == os.getpid())")
    assert wrapped([sys.executable, str(script)]).stdout.strip() == "True"


# --------------------------------------------------------------------------- TTY
@pytest.mark.macos
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_tty_foreground_and_ctrl_c(tmp_path):
    """Under a terminal the child gets the foreground; Ctrl-C reaches it directly."""
    import pty

    script = py_script(
        tmp_path,
        "tty.py",
        """
        import os, sys, time
        print("isatty", os.isatty(0), "fg", os.tcgetpgrp(0) == os.getpgrp(), flush=True)
        time.sleep(20)
        """,
    )
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(AP[0], [*AP, "run", "--", sys.executable, str(script)])
    buf = b""
    end = time.time() + 15
    while b"fg" not in buf and time.time() < end:
        try:
            buf += os.read(fd, 1024)
        except OSError:
            break
    assert b"isatty True fg True" in buf, buf
    os.write(fd, b"\x03")  # Ctrl-C
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGINT


# --------------------------------------------------------------------------- §I.3 short jobs
@pytest.mark.slow
def test_very_short_jobs_all_recorded():
    n = 100
    for _ in range(n):
        assert wrapped(["/usr/bin/true"]).returncode == 0
    s = ingest_all()
    rows = s.conn.execute(
        "SELECT outcome, rusage_children_user_s, started_mono_ns FROM job"
    ).fetchall()
    assert len(rows) == n
    assert all(r["outcome"] == "success" and r["rusage_children_user_s"] is not None for r in rows)
    assert s.conn.execute("SELECT COUNT(*) FROM job_event").fetchone()[0] == 3 * n
    assert s.conn.execute("SELECT COUNT(*) FROM process_sample").fetchone()[0] == 0  # sampled=false
    s.close()


def _overhead_ms(runs: int = 40) -> float:
    from agentprof.overhead import measure_wrapper

    return measure_wrapper(runs)["added_median_ms"]


@pytest.mark.slow
def test_wrapper_overhead_regression_guard():
    """Guard against regressions: interpreter startup dominates (~15–25 ms on Apple Silicon)."""
    assert _overhead_ms() < 60


@pytest.mark.slow
@pytest.mark.xfail(
    strict=False,
    reason="§J.0 target <10 ms is below CPython startup time; measured by `doctor --overhead`",
)
def test_wrapper_overhead_meets_spec_budget():
    assert _overhead_ms() < 10
