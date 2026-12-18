"""Environment for the commands agentprof runs (tool lookup and PATH).

Neutral ground shared by ``cleanup`` (which deletes) and ``steward`` (which the always-running
collector imports): the collector must never load the deleting module, even indirectly.
"""

from __future__ import annotations

import os
import shutil
import subprocess

# launchd starts agentprof with a minimal PATH; these hold the usual developer tools.
EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/local/share/dotnet", "~/.local/bin")


def env() -> dict[str, str]:
    """The caller's environment minus GIT_* (a stray GIT_DIR would point every check at the
    wrong repository), with the usual tool directories on PATH."""
    out = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    extra = [os.path.expanduser(p) for p in EXTRA_PATH]
    out["PATH"] = os.pathsep.join([*extra, out.get("PATH", "/usr/bin:/bin")])
    return out


def which(tool: str) -> str | None:
    return shutil.which(tool, path=env()["PATH"])


def run(argv, *, timeout: float, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd,
        env=env(),
        stdin=subprocess.DEVNULL,
    )
