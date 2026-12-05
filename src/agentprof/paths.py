"""Filesystem locations.

Deliberately dependency-free (no dataclasses, no psutil): the job wrapper imports this
module on every wrapped command, so import cost matters.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "agentprof"
LAUNCHD_LABEL = "com.agentprof.collector"


def default_home() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / APP_NAME


def home() -> Path:
    env = os.environ.get("AGENTPROF_HOME")
    return Path(env).expanduser() if env else default_home()


def config_path() -> Path:
    env = os.environ.get("AGENTPROF_CONFIG")
    return Path(env).expanduser() if env else home() / "config.toml"


def db_path() -> Path:
    return home() / "agentprof.db"


def spool_dir() -> Path:
    return home() / "spool"


def spool_done_dir() -> Path:
    return spool_dir() / "done"


def reports_dir() -> Path:
    return home() / "reports"


def logs_dir() -> Path:
    return home() / "logs"


def status_file() -> Path:
    """Heartbeat written by the collector every cycle; read by `agentprof status`."""
    return home() / "collector-status.json"


def lock_file() -> Path:
    """Single-writer lock: only one collector may hold it."""
    return home() / "collector.lock"


def disabled_marker() -> Path:
    """Present when the collector disabled itself after a crash loop."""
    return home() / "collector.disabled"


def starts_file() -> Path:
    """Recent collector start timestamps, used for crash-loop detection."""
    return home() / "collector-starts.json"


def cleanup_lock() -> Path:
    """Held by a running `agentprof cleanup`, so two runs never overlap."""
    return home() / "cleanup.lock"


def cleanup_state_file() -> Path:
    """When the collector last started an automatic cleanup (survives collector restarts)."""
    return home() / "cleanup-state.json"


def cleanup_inbox() -> Path:
    """Finished cleanup runs drop a JSON summary here; the collector logs and removes it."""
    return home() / "cleanup-inbox"


def worktree_keep_file() -> Path:
    """Worktree folder names (one per line) that cleanup must never list or remove."""
    return home() / "worktree-keep.txt"


def launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def plist_path() -> Path:
    return launch_agents_dir() / f"{LAUNCHD_LABEL}.plist"
