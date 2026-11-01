"""LaunchAgent install/start/stop/status (spec §E.3). User domain only (``gui/<uid>``)."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from string import Template
from xml.sax.saxutils import escape

from agentprof import paths

LABEL = paths.LAUNCHD_LABEL


def _template_text() -> str:
    candidates = [
        Path(__file__).parent / "launchd" / f"{LABEL}.plist",  # installed wheel
        Path(__file__).resolve().parents[2] / "launchd" / f"{LABEL}.plist",  # source tree
    ]
    for c in candidates:
        if c.exists():
            return c.read_text(encoding="utf-8")
    raise FileNotFoundError("LaunchAgent template not found")


def render_plist(python: str | None = None) -> str:
    home = paths.home()
    values = {
        "label": LABEL,
        "python": python or sys.executable,
        "home": str(home),
        "logs": str(paths.logs_dir()),
        "path": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
    }
    text = Template(_template_text()).substitute({k: escape(v) for k, v in values.items()})
    plistlib.loads(text.encode())  # validate
    return text


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=15)


def install() -> Path:
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    target = paths.plist_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    text = render_plist()
    if not target.exists() or target.read_text(encoding="utf-8") != text:
        target.write_text(text, encoding="utf-8")
        if is_loaded():
            _launchctl("bootout", f"{_domain()}/{LABEL}")
    return target


def is_loaded() -> bool:
    return _launchctl("print", f"{_domain()}/{LABEL}").returncode == 0


def start() -> tuple[bool, str]:
    """Idempotent: install (if needed) and start the LaunchAgent."""
    if shutil.which("launchctl") is None:
        return False, "launchctl not found (macOS only); use `agentprof start --foreground`"
    plist = install()
    if is_loaded():
        r = _launchctl("kickstart", f"{_domain()}/{LABEL}")
    else:
        r = _launchctl("bootstrap", _domain(), str(plist))
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip()
    return True, f"started {LABEL}"


def stop() -> tuple[bool, str]:
    if not is_loaded():
        return True, "not running"
    r = _launchctl("bootout", f"{_domain()}/{LABEL}")
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip()
    return True, f"stopped {LABEL}"


def state() -> dict:
    """Parse ``launchctl print`` for state/pid/last exit code."""
    out: dict = {"installed": paths.plist_path().exists(), "loaded": False}
    if shutil.which("launchctl") is None:
        return out
    r = _launchctl("print", f"{_domain()}/{LABEL}")
    if r.returncode != 0:
        return out
    out["loaded"] = True
    for key, pat in (
        ("state", r"^\s*state = (\S+)"),
        ("pid", r"^\s*pid = (\d+)"),
        ("last_exit", r"^\s*last exit code = (.+)$"),
        ("runs", r"^\s*runs = (\d+)"),
    ):
        m = re.search(pat, r.stdout, re.MULTILINE)
        if m:
            out[key] = m.group(1).strip()
    return out


def uninstall(purge: bool = False) -> list[str]:
    msgs = [stop()[1]]
    p = paths.plist_path()
    if p.exists():
        p.unlink()
        msgs.append(f"removed {p}")
    if purge:
        home = paths.home()
        if home.exists():
            shutil.rmtree(home)
            msgs.append(f"purged {home}")
    else:
        msgs.append(f"data kept at {paths.home()} (use --purge to delete)")
    return msgs
