"""Shared test helpers (imported by tests; not a test module)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

AP_BIN = Path(sys.executable).parent / "agentprof"
AP = [str(AP_BIN)] if AP_BIN.exists() else [sys.executable, "-m", "agentprof"]


def ap(*args: str, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("timeout", 60)
    return subprocess.run([*AP, *args], **kw)


def wrapped(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return ap("run", "--", *cmd, **kw)


def py_script(tmp: Path, name: str, body: str) -> Path:
    p = tmp / name
    p.write_text(textwrap.dedent(body))
    return p


def ingest_all():
    """Open the writer store and run one ingest pass; returns the store (caller closes)."""
    from agentprof import paths
    from agentprof.ingest import Ingester
    from agentprof.store import Store

    s = Store.open(paths.db_path(), host_id="test-host")
    Ingester(s, paths.spool_dir()).scan()
    return s


def wait_for(pred, timeout: float = 10.0, interval: float = 0.02) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(interval)
    return False


def wait_line(stream, expect: str, timeout: float = 10.0) -> str:
    """Read lines from a text stream until one contains ``expect``."""
    import select

    end = time.monotonic() + timeout
    buf = ""
    while time.monotonic() < end:
        r, _, _ = select.select([stream], [], [], 0.1)
        if r:
            line = stream.readline()
            if not line:
                break
            buf += line
            if expect in line:
                return buf
    raise TimeoutError(f"did not see {expect!r}; got {buf!r}")


# A tiny fake limiter (spec §I.2, §I.14): N slots implemented with fcntl locks on slot
# files, granted first-come-first-served (each waiter takes a ticket file; only the oldest
# ticket may try the slots). The slot lock is inherited across exec and released when the
# command exits.
FAKE_LIMITER = """\
#!{python}
import fcntl, os, sys, time
slots = int(os.environ.get("FAKE_LIMIT", "2"))
d = os.environ["FAKE_LIMIT_DIR"]
os.makedirs(d, exist_ok=True)
ticket = os.path.join(d, f"wait-{{time.time_ns():020d}}-{{os.getpid()}}")
open(ticket, "w").close()
while True:
    waiting = sorted(n for n in os.listdir(d) if n.startswith("wait-"))
    if waiting and os.path.join(d, waiting[0]) == ticket:
        for i in range(slots):
            fd = os.open(os.path.join(d, f"slot{{i}}"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            os.unlink(ticket)
            os.set_inheritable(fd, True)
            os.execvp(sys.argv[1], sys.argv[1:])
    time.sleep(0.01)
"""


def make_fake_limiter(tmp: Path) -> Path:
    p = tmp / "fake_limiter"
    p.write_text(FAKE_LIMITER.format(python=sys.executable))
    p.chmod(0o755)
    return p


def env_with(**kv) -> dict:
    e = dict(os.environ)
    e.update({k: str(v) for k, v in kv.items()})
    return e
