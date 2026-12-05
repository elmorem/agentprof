"""The collector's side of disk cleanup: when to start a run, how to start it, and reading
what it reported back. Nothing here deletes anything outside agentprof's own data directory;
the deleting code lives in ``cleanup.py``, which the collector never imports (an invariant test
pins this), so the always-running observer cannot call it by accident.

Runs talk to the collector through files, because the collector is the single DB writer:

* ``cleanup.lock`` is held by a running ``agentprof cleanup`` (runs never overlap);
* ``cleanup-state.json`` records the last automatic launch (run id, level, wall time) so the
  cooldown survives collector restarts;
* ``cleanup-inbox/<run id>.json`` is the summary a run leaves; the collector logs and removes it.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

from agentprof import paths
from agentprof.sampler.diskwatch import LEVELS

__all__ = ["LEVELS"]
CLOCK_SKEW_S = 300  # a saved launch time further in the future than this is ignored
LOG_MAX_BYTES = 5 * 1024**2


# ------------------------------------------------------------------------------------ lock
class Locked(RuntimeError):
    pass


class CleanupLock:
    def __enter__(self):
        paths.home().mkdir(parents=True, exist_ok=True)
        self.fd = os.open(paths.cleanup_lock(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self.fd)
            raise Locked("another agentprof cleanup is running") from exc
        return self

    def __exit__(self, *_exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def cleanup_running() -> bool:
    """Probe the lock without taking it for long (a shared lock fails while a run holds it)."""
    paths.home().mkdir(parents=True, exist_ok=True)
    fd = os.open(paths.cleanup_lock(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ----------------------------------------------------------------------------------- inbox
def new_run_id() -> str:
    return f"{int(time.time() * 1000)}-{os.getpid()}"


def write_inbox(summary: dict) -> Path | None:
    d = paths.cleanup_inbox()
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{summary['id']}.tmp"
        tmp.write_text(json.dumps(summary))
        dest = d / f"{summary['id']}.json"
        tmp.replace(dest)
        return dest
    except OSError:
        return None


def read_inbox() -> list[tuple[Path, dict | None]]:
    """Each summary file with its content, or ``None`` when it is unreadable or not a dict."""
    d = paths.cleanup_inbox()
    if not d.is_dir():
        return []
    out: list[tuple[Path, dict | None]] = []
    for f in sorted(d.glob("*.json")):
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            data = None
        out.append((f, data if isinstance(data, dict) else None))
    return out


def tidy_inbox(max_age_s: float = 86400) -> None:
    """Remove temp files a crashed run left half-written."""
    d = paths.cleanup_inbox()
    if not d.is_dir():
        return
    now = time.time()
    for f in d.glob(".*.tmp"):
        try:
            if now - f.stat().st_mtime > max_age_s:
                f.unlink()
        except OSError:
            pass


# ----------------------------------------------------------------------------------- state
def load_state() -> dict:
    try:
        data = json.loads(paths.cleanup_state_file().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> bool:
    f = paths.cleanup_state_file()
    try:
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(f)
        return True
    except OSError:
        return False


def should_launch(cfg, level: str, state: dict, now: float) -> bool:
    """Whether to start an automatic run for ``level`` now (``cfg`` is a ``DiskConfig``).

    One run per ``cooldown_h``, except that a level worse than the last run's starts one at
    once. A launch time in the future (a clock that was briefly wrong) does not block runs.
    """
    if not (cfg.enabled and cfg.auto_clean) or level not in ("clean", "urgent"):
        return False
    last_ts, last_level = state.get("last_start_epoch"), state.get("last_level")
    if not isinstance(last_ts, (int, float)) or last_ts > now + CLOCK_SKEW_S:
        return True
    if last_level in LEVELS and LEVELS.index(level) > LEVELS.index(last_level):
        return True
    return now - last_ts >= cfg.cooldown_h * 3600


# ---------------------------------------------------------------------------------- launch
def launch_argv(level: str, run_id: str, python: str) -> list[str]:
    """``/usr/bin/nice`` starts the run at low priority. This lowers the priority of
    agentprof's own child only; agentprof never re-prioritizes any other process."""
    return ["/usr/bin/nice", "-n", "10", python, "-m", "agentprof", "cleanup", "--auto",
            "--level", level, "--run-id", run_id]  # fmt: skip


def launch_auto(level: str, run_id: str) -> None:
    """Start ``agentprof cleanup --auto`` detached, logging to logs/cleanup.log."""
    import sys

    log_dir = paths.logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "cleanup.log"
    try:
        if log_path.stat().st_size > LOG_MAX_BYTES:
            log_path.replace(log_path.with_suffix(".log.1"))
    except OSError:
        pass
    with open(log_path, "ab") as log:
        subprocess.Popen(
            launch_argv(level, run_id, sys.executable),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
