"""``agentprof run -- <command>``: behaviorally invisible job wrapper (spec §F.3).

Contract (must hold):

1. argv, cwd and environment pass through unchanged; the only addition is
   ``AGENTPROF_JOB_ID`` (and only when not already set).
2. stdin/stdout/stderr are inherited file descriptors - no pipes, no capture.
3. Exit status mirrors the child. A signal-terminated child makes the wrapper terminate
   with the *same signal* (so shells report ``128+N`` and Python callers see ``-N``,
   exactly like running the command directly). If re-raising is impossible the wrapper
   exits ``128+N``.
4. SIGINT/SIGTERM/SIGHUP/SIGQUIT/SIGUSR1/SIGUSR2 received by the wrapper are forwarded to
   the child's process group; the wrapper keeps waiting for as long as the child runs.
5. The child runs in a fresh process group (its pgid identifies the job for attribution).
   When the wrapper owns the terminal foreground, the child's group is made the
   foreground group (like a shell does), so Ctrl-C / Ctrl-Z / TTY input reach the child
   directly; Ctrl-Z stop/continue is propagated.
6. Telemetry failures are swallowed (``AGENTPROF_DEBUG=1`` prints them to stderr).
7. The wrapper never interacts with limiter slots.
8. No network; spool lines are < 1 KB; at most 32 events per job.

Nested use (queue time): when ``AGENTPROF_JOB_ID`` is already set *and* that job's spool
file exists, this invocation is running inside a limiter that an outer wrapper launched::

    agentprof run -- <limiter> agentprof run -- pytest ...

The inner invocation records a ``granted`` event for the outer job and then ``exec``\\ s the
command in place (no supervision, no extra process).

Startup cost matters here (it is added to every wrapped command), so this module avoids
pathlib, dataclasses, psutil and the full config loader.
"""

from __future__ import annotations

import errno
import os
import signal
import sys
import time
from datetime import UTC, datetime

from agentprof.jobs import events as ev
from agentprof.jobs.categories import categorize, sanitize_category
from agentprof.jobs.outcome import classify, merged_rules

FORWARDED_SIGNALS = tuple(
    s
    for s in (
        getattr(signal, "SIGINT", None),
        getattr(signal, "SIGTERM", None),
        getattr(signal, "SIGHUP", None),
        getattr(signal, "SIGQUIT", None),
        getattr(signal, "SIGUSR1", None),
        getattr(signal, "SIGUSR2", None),
    )
    if s is not None
)
# Python sets these to SIG_IGN at startup; a directly-run command would see SIG_DFL.
_PYTHON_IGNORED = tuple(
    s for s in (getattr(signal, "SIGPIPE", None), getattr(signal, "SIGXFSZ", None)) if s
)

_MONO = getattr(time, "CLOCK_MONOTONIC", None)


# --------------------------------------------------------------------------- clocks
def _mono_ns() -> int:
    return time.clock_gettime_ns(_MONO) if _MONO is not None else time.monotonic_ns()


def _utc(epoch_ns: int) -> str:
    secs, rem = divmod(epoch_ns, 1_000_000_000)
    return datetime.fromtimestamp(secs, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S") + (
        f".{rem // 1000:06d}Z"
    )


def _now() -> tuple[str, int]:
    return _utc(time.time_ns()), _mono_ns()


# --------------------------------------------------------------------------- settings
def _home() -> str:
    env = os.environ.get("AGENTPROF_HOME")
    if env:
        return os.path.expanduser(env)
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "agentprof")
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share"
    )
    return os.path.join(xdg, "agentprof")


def _settings() -> dict:
    """Minimal config read for the hot path; any error -> safe defaults."""
    out = {
        "argv_level": "category",
        "redact_patterns": [],
        "outcome": None,
        "categories": {},
    }
    try:
        path = os.environ.get("AGENTPROF_CONFIG") or os.path.join(_home(), "config.toml")
        if not os.path.exists(path):
            return out
        import tomllib

        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        privacy = data.get("privacy") or {}
        level = privacy.get("argv_level", "category")
        out["argv_level"] = level if level in ("category", "normalized", "none") else "category"
        out["redact_patterns"] = list(privacy.get("redact_patterns") or [])
        out["outcome"] = data.get("outcome")
        out["categories"] = dict((data.get("categories") or {}).get("extra") or {})
    except Exception:
        ev._debug("config read failed; using defaults")
    return out


def _git_root(start: str) -> str | None:
    """Walk up to the nearest directory containing ``.git`` (no subprocess: too slow)."""
    cur = start
    for _ in range(64):
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return None


def _repo_label(git_root: str) -> str:
    """Basename of the main repository, resolving linked worktrees to their parent repo."""
    dotgit = os.path.join(git_root, ".git")
    try:
        if os.path.isfile(dotgit):
            with open(dotgit, encoding="utf-8", errors="replace") as fh:
                line = fh.readline().strip()
            if line.startswith("gitdir:"):
                gitdir = line.split(":", 1)[1].strip()
                marker = os.sep + ".git" + os.sep + "worktrees" + os.sep
                if marker in gitdir:
                    return os.path.basename(gitdir.split(marker, 1)[0])
    except OSError:
        pass
    return os.path.basename(git_root)


# --------------------------------------------------------------------------- telemetry
class _Telemetry:
    """Wraps every telemetry action so that nothing here can affect the wrapped command."""

    def __init__(self, job_id: str, side: str | None = None) -> None:
        self.writer: ev.SpoolWriter | None = None
        try:
            self.writer = ev.SpoolWriter(os.path.join(_home(), "spool"), job_id, side)
        except Exception:
            ev._debug("telemetry init failed")

    def emit(self, event: str, detail: dict | None = None, at: tuple[str, int] | None = None):
        if self.writer is None:
            return
        try:
            ts, mono = at or _now()
            self.writer.emit(event, ts, mono, detail)
        except Exception:
            ev._debug("telemetry emit failed")

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()


def _describe(argv: list[str], settings: dict, category_override: str | None, repo_override):
    """Compute the redacted job description. Raises are caught by the caller."""
    from agentprof import redact

    cwd = os.getcwd()
    root = _git_root(cwd)
    if category_override:
        category = sanitize_category(category_override)
    elif settings["argv_level"] == "none":
        category = "other"
    else:
        category = categorize(argv, settings["categories"])
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    return {
        "category": category,
        "argv_redacted": redact.redact_argv(
            argv,
            settings["argv_level"],
            repo_root=root,
            extra_patterns=settings["redact_patterns"],
        ),
        "cwd_hash": redact.hash_value(cwd),
        "repo_label": sanitize_category(repo_override)
        if repo_override
        else (_repo_label(root) if root else None),
        "claude_session_hash": redact.hash_value(session) if session else None,
    }


# --------------------------------------------------------------------------- process control
def _original_dispositions() -> dict[int, object]:
    """Signal dispositions as a directly-run command would inherit them."""
    orig: dict[int, object] = {}
    for sig in FORWARDED_SIGNALS:
        handler = signal.getsignal(sig)
        if sig == signal.SIGINT and handler is signal.default_int_handler:
            handler = signal.SIG_DFL  # Python's own handler replaced an inherited SIG_DFL
        orig[sig] = handler if handler in (signal.SIG_IGN, signal.SIG_DFL) else signal.SIG_DFL
    return orig


def _foreground_tty() -> int | None:
    """fd 0 if stdin is a terminal and our process group currently owns its foreground."""
    try:
        if os.isatty(0) and os.tcgetpgrp(0) == os.getpgrp():
            return 0
    except OSError:
        pass
    return None


def _set_foreground(fd: int, pgid: int) -> None:
    """tcsetpgrp with SIGTTOU ignored (a background caller would otherwise be stopped)."""
    old = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    try:
        os.tcsetpgrp(fd, pgid)
    except OSError:
        pass
    finally:
        signal.signal(signal.SIGTTOU, old)


def _exec_child(argv, err_w: int, tty_fd: int | None, orig: dict, env: dict, mask) -> None:
    """Runs in the forked child; never returns."""
    try:
        try:
            os.setpgid(0, 0)
        except OSError:
            pass
        if tty_fd is not None:
            _set_foreground(tty_fd, os.getpgrp())
        for sig, disp in orig.items():
            signal.signal(sig, disp)
        for sig in _PYTHON_IGNORED:
            signal.signal(sig, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        os.execvpe(argv[0], argv, env)
    except OSError as exc:
        code = 127 if exc.errno == errno.ENOENT else 126
        try:
            os.write(err_w, str(exc.errno or 0).encode())
            os.write(2, f"agentprof: {argv[0]}: {exc.strerror}\n".encode(errors="replace"))
        except OSError:
            pass
        os._exit(code)
    except BaseException:
        os._exit(127)
    os._exit(127)  # pragma: no cover - execvpe does not return


def _terminate_like(status_signal: int) -> None:
    """Die from the same signal the child died from; fall back to exit(128+N)."""
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    try:
        signal.signal(status_signal, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [status_signal])
        os.kill(os.getpid(), status_signal)
        time.sleep(0.05)
    except Exception:
        pass
    os._exit(128 + status_signal)


def _rusage_detail(ru) -> dict:
    maxrss = int(getattr(ru, "ru_maxrss", 0) or 0)
    if sys.platform != "darwin":
        maxrss *= 1024  # Linux reports KiB; macOS reports bytes
    return {
        "rusage_user_s": round(float(ru.ru_utime), 6),
        "rusage_sys_s": round(float(ru.ru_stime), 6),
        "rusage_maxrss_bytes": maxrss,
    }


def _nested_marker(argv: list[str], job_id: str) -> int:
    """Inside a limiter launched by an outer wrapper: record `granted`, then exec in place."""
    tel = _Telemetry(job_id, side=f"granted-{os.getpid()}")
    tel.emit(ev.GRANTED, {"nested": True, "wrapper_pid": os.getpid()})
    tel.close()
    for sig in _PYTHON_IGNORED:
        signal.signal(sig, signal.SIG_DFL)
    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        os.write(2, f"agentprof: {argv[0]}: {exc.strerror}\n".encode(errors="replace"))
        return 127 if exc.errno == errno.ENOENT else 126
    return 127  # pragma: no cover


def run(
    argv: list[str],
    *,
    category: str | None = None,
    repo: str | None = None,
    new_job: bool = False,
) -> int:
    """Run ``argv`` under the wrapper contract. Returns the exit code (or does not return)."""
    if not argv:
        os.write(2, b"agentprof run: missing command (usage: agentprof run -- <command> ...)\n")
        return 2
    requested_at = _now()

    inherited = os.environ.get("AGENTPROF_JOB_ID")
    if inherited and not new_job and ev.is_valid_job_id(inherited):
        outer_spool = os.path.join(_home(), "spool", ev.spool_filename(inherited))
        if os.path.exists(outer_spool):
            return _nested_marker(argv, inherited)
    job_id = inherited if (inherited and ev.is_valid_job_id(inherited)) else ev.new_job_id()

    env = os.environ.copy()
    env.setdefault("AGENTPROF_JOB_ID", job_id)
    if new_job:
        env["AGENTPROF_JOB_ID"] = job_id

    settings: dict = {"argv_level": "category", "outcome": None, "categories": {}}
    tel = _Telemetry(job_id)
    job_category = "other"
    try:
        settings = _settings()
        desc = _describe(argv, settings, category, repo)
        job_category = desc["category"]
        desc.update({"wrapper_pid": os.getpid(), "wrapper_pgid": os.getpgrp()})
        tel.emit(ev.REQUESTED, desc, at=requested_at)
    except Exception:
        ev._debug("could not describe job")

    orig = _original_dispositions()
    tty_fd = _foreground_tty()
    received: list[int] = []
    child = {"pid": None}

    def _forward(signum, _frame):
        received.append(signum)
        pid = child["pid"]
        if pid is None:
            return
        try:
            os.killpg(pid, signum)
        except OSError:
            try:
                os.kill(pid, signum)
            except OSError:
                pass

    # Block forwarded signals across fork so none is lost before the child pid is known.
    orig_mask = signal.pthread_sigmask(signal.SIG_BLOCK, FORWARDED_SIGNALS)
    for sig in FORWARDED_SIGNALS:
        if orig.get(sig) is not signal.SIG_IGN:
            signal.signal(sig, _forward)

    err_r, err_w = os.pipe()  # close-on-exec: EOF means exec succeeded
    try:
        pid = os.fork()
    except OSError as exc:
        signal.pthread_sigmask(signal.SIG_SETMASK, orig_mask)
        os.write(2, f"agentprof: fork failed: {exc.strerror}\n".encode(errors="replace"))
        tel.emit(ev.FINISHED, {"exit_code": 126, "outcome": "infra_failure", "reason": "fork"})
        tel.close()
        return 126
    if pid == 0:
        os.close(err_r)
        _exec_child(argv, err_w, tty_fd, orig, env, orig_mask)

    os.close(err_w)
    child["pid"] = pid
    try:
        os.setpgid(pid, pid)  # also done in the child; whichever runs first wins
    except OSError:
        pass
    if tty_fd is not None:
        _set_foreground(tty_fd, pid)
    signal.pthread_sigmask(signal.SIG_SETMASK, orig_mask)

    exec_errno = b""
    while True:
        try:
            chunk = os.read(err_r, 64)
        except InterruptedError:
            continue
        if not chunk:
            break
        exec_errno += chunk
    os.close(err_r)
    exec_failed = bool(exec_errno)
    if not exec_failed:
        tel.emit(ev.STARTED, {"child_pid": pid, "pgid": pid, "tty": tty_fd is not None})

    status, ru = _wait(pid, tty_fd)

    if tty_fd is not None:
        _set_foreground(tty_fd, os.getpgrp())

    exit_code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else None
    sig_num = os.WTERMSIG(status) if os.WIFSIGNALED(status) else None
    try:
        outcome, classification = classify(
            category=job_category,
            exit_code=exit_code,
            signal_number=sig_num,
            exec_failed=exec_failed,
            signals_received=received,
            rules=merged_rules(settings.get("outcome")),
        )
        detail = {
            "exit_code": exit_code,
            "signal_number": sig_num,
            "outcome": outcome,
            "classification": classification,
            "signals_received": received[:8],
        }
        if exec_failed:
            detail["exec_errno"] = int(exec_errno or b"0")
        if ru is not None:
            detail.update(_rusage_detail(ru))
        tel.emit(ev.CANCELLED if outcome == "cancelled" and sig_num else ev.FINISHED, detail)
    except Exception:
        ev._debug("could not record finish")
    tel.close()

    if sig_num is not None:
        _terminate_like(sig_num)
    return exit_code if exit_code is not None else 1


def _wait(pid: int, tty_fd: int | None):
    """Wait for the child, propagating terminal job control (Ctrl-Z / fg / bg)."""
    flags = os.WUNTRACED if tty_fd is not None else 0
    while True:
        try:
            _, status, ru = os.wait4(pid, flags)
        except InterruptedError:
            continue
        except ChildProcessError:
            return 0, None
        if os.WIFSTOPPED(status):
            # Child was stopped (Ctrl-Z): hand the terminal back and stop ourselves so the
            # shell sees the job as stopped. On SIGCONT, resume the child.
            if tty_fd is not None:
                _set_foreground(tty_fd, os.getpgrp())
            try:
                os.kill(os.getpid(), signal.SIGSTOP)
            except OSError:
                pass
            if tty_fd is not None:
                try:
                    if os.tcgetpgrp(tty_fd) == os.getpgrp():
                        _set_foreground(tty_fd, pid)  # resumed with `fg`
                except OSError:
                    pass
            try:
                os.killpg(pid, signal.SIGCONT)
            except OSError:
                pass
            continue
        return status, ru
