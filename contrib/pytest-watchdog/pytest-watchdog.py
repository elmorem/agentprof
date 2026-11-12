#!/usr/bin/python3
"""Stop a Claude Code session's pytest run when its memory runs away.

Started (detached) by ~/.claude/hooks/pytest-guard.sh each time it lets a pytest command
through. It watches every pytest run descending from that session's Claude Code process
("the anchor") and, every --interval seconds, sums the phys_footprint of each run's whole
process tree (pytest, its xdist workers and anything they spawn). phys_footprint includes
compressed and swapped memory, unlike RSS: a leaking worker can show ~60 MB resident while
holding ~13 GB.

* At --warn-gb (default 4) a note is left once for the session (no action); agentprof records
  it as a gate event with decision "warned" (stops are recorded as "rejected").
* At --max-gb (default 8) the run's processes get SIGTERM, then SIGKILL after --grace seconds, and a note
  explains why. Only processes in that run's tree are signalled - never anything else.

Notes are delivered to the agent by pytest-watchdog-notify.sh (a PostToolUse hook). One
watchdog per anchor (flock); later pytest commands from the same session just refresh its
idle timer. It exits once no run is left and nothing new was started for --idle seconds.

``--machine-total`` instead prints the combined footprint of every pytest run on this machine
(all sessions, this user) in bytes and exits; pytest-guard.sh uses it to refuse new runs while
the runs already going hold too much memory together.

Standard library only; runs on macOS's /usr/bin/python3 (3.9).
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import fcntl
import os
import re
import signal
import struct
import subprocess
import sys
import time

GIB = 1024**3
# Same rule as pytest-guard.sh / agentprof: a process whose argv runs pytest.
PYTEST_ARGV_RE = re.compile(r"(bin/pytest|-m pytest)( |$)")
# ... and only a Python interpreter can be a run. The shell Claude Code uses to run a command
# carries the command text in its own argv (`zsh -c '... pytest ...'`) and must never match.
PYTHON_RE = re.compile(r"^[Pp]ython[0-9.]*$")
STATE_DIR = os.path.expanduser("~/.claude/hooks/state/pytest-watchdog")

_libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
_libc = ctypes.CDLL(None)


class _RusageInfoV0(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
    ]


# ------------------------------------------------------------------ process table (macOS)
def children(pid: int) -> list[int]:
    buf = (ctypes.c_int * 4096)()
    n = _libproc.proc_listchildpids(pid, buf, ctypes.sizeof(buf))
    return [buf[i] for i in range(max(0, min(n, 4096))) if buf[i] > 0]


def all_pids() -> list[int]:
    n = _libproc.proc_listallpids(None, 0)
    buf = (ctypes.c_int * (max(n, 0) + 256))()
    n = _libproc.proc_listallpids(buf, ctypes.sizeof(buf))
    return [buf[i] for i in range(max(0, min(n, len(buf)))) if buf[i] > 0]


def name(pid: int) -> str:
    buf = ctypes.create_string_buffer(256)
    n = _libproc.proc_name(pid, buf, ctypes.sizeof(buf))
    return buf.value.decode("utf-8", "replace") if n > 0 else ""


def footprint(pid: int) -> int:
    info = _RusageInfoV0()
    if _libproc.proc_pid_rusage(pid, 0, ctypes.byref(info)) != 0:
        return 0
    return int(info.ri_phys_footprint)


def argv(pid: int) -> list[str] | None:
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(0)
    if _libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 8:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if _libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return None
    raw = buf.raw[: size.value]
    argc = struct.unpack_from("i", raw)[0]
    rest = raw[4:]
    rest = rest[rest.index(b"\0") :].lstrip(b"\0")  # skip the executable path
    return [a.decode("utf-8", "replace") for a in rest.split(b"\0")[:argc]]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class ProcTable:
    """The live process table; tests substitute a fake with the same methods."""

    all_pids = staticmethod(all_pids)
    name = staticmethod(name)
    children = staticmethod(children)
    footprint = staticmethod(footprint)
    argv = staticmethod(argv)
    alive = staticmethod(alive)


# ------------------------------------------------------------------ logic
def descendants(table, root: int) -> list[int]:
    out, stack, seen = [], [root], {root}
    while stack:
        for c in table.children(stack.pop()):
            if c not in seen:
                seen.add(c)
                out.append(c)
                stack.append(c)
    return out


def pytest_runs(table, anchor: int, argv_cache: dict) -> dict[int, list[int]]:
    """``{pytest_root_pid: [pids in its tree incl. itself]}`` for runs under ``anchor``.

    A pytest process nested inside another run's tree belongs to the outer run.
    """
    runs: dict[int, list[int]] = {}
    claimed: set[int] = set()
    stack = [anchor]
    seen = {anchor}
    order: list[int] = []
    while stack:  # breadth-ish walk so outer runs are found before nested ones
        pid = stack.pop(0)
        for c in table.children(pid):
            if c not in seen:
                seen.add(c)
                order.append(c)
                stack.append(c)
    for pid in order:
        if pid in claimed:
            continue
        if pid not in argv_cache:
            a = table.argv(pid)
            is_python = bool(a) and bool(PYTHON_RE.match(os.path.basename(a[0])))
            argv_cache[pid] = " ".join(a) if is_python else ""
        if is_run(argv_cache[pid]):
            tree = [pid, *descendants(table, pid)]
            runs[pid] = tree
            claimed.update(tree)
    return runs


def is_run(argv_text: str) -> bool:
    return bool(PYTEST_ARGV_RE.search(argv_text)) and "agentprof run" not in argv_text


def machine_runs(table) -> dict[int, list[int]]:
    """``{pytest_root_pid: [pids in its tree]}`` for every pytest run on the machine that this
    user can read (other users' argv is not readable). Nested runs belong to the outer run."""
    roots = []
    for pid in table.all_pids():
        if not PYTHON_RE.match(table.name(pid) or ""):  # cheap filter before reading argv
            continue
        a = table.argv(pid)
        if a and PYTHON_RE.match(os.path.basename(a[0])) and is_run(" ".join(a)):
            roots.append(pid)
    trees = {r: [r, *descendants(table, r)] for r in roots}
    nested = {p for r, t in trees.items() for p in t if p != r}
    return {r: t for r, t in trees.items() if r not in nested}


def machine_total(table) -> int:
    """Combined footprint (bytes) of every pytest run on the machine; a pid counted once."""
    pids = {p for tree in machine_runs(table).values() for p in tree}
    return sum(table.footprint(p) for p in pids)


def gb(n: int) -> str:
    return f"{n / GIB:.1f} GB"


class Watchdog:
    def __init__(self, table, anchor: int, *, max_gb: float, warn_gb: float, grace: float):
        self.table = table
        self.anchor = anchor
        self.max_b = int(max_gb * GIB)
        self.warn_b = int(warn_gb * GIB)
        self.grace = grace
        self.argv_cache: dict[int, str] = {}
        self.warned: set[int] = set()
        self.stopped: set[int] = set()
        self.notes: list[str] = []
        # (decision, pid, bytes, limit GB) for agentprof: "rejected" per stop, "warned" per warning
        self.events: list[tuple[str, int, int, float]] = []

    def step(self, kill=os.kill, sleep=time.sleep) -> int:
        """One check; returns the number of runs currently alive."""
        runs = pytest_runs(self.table, self.anchor, self.argv_cache)
        for root, tree in runs.items():
            if root in self.stopped:
                continue
            total = sum(self.table.footprint(p) for p in tree)
            cmd = self.argv_cache.get(root, "pytest")
            if total >= self.max_b:
                self.stopped.add(root)
                self._stop(tree, kill, sleep)
                self.events.append(("rejected", root, total, self.max_b / GIB))
                self.notes.append(
                    f"pytest-watchdog STOPPED your test run (pid {root}, `{short(cmd)}`): its "
                    f"processes grew to {gb(total)} of memory, over this machine's "
                    f"{gb(self.max_b)} per-run limit. A test run that large almost always means "
                    "a memory leak in the tests (fixtures or caches that keep growing, data "
                    "never released, an unbounded DuckDB/pandas load) - it was stopped to keep "
                    "the machine from freezing. Do not rerun the same command unchanged: run a "
                    "narrower target (one file or -k expression) to find the test that grows, "
                    "and fix the leak."
                )
            elif total >= self.warn_b and root not in self.warned:
                self.warned.add(root)
                self.events.append(("warned", root, total, self.warn_b / GIB))
                self.notes.append(
                    f"pytest-watchdog warning: your test run (pid {root}, `{short(cmd)}`) is "
                    f"using {gb(total)} of memory; it will be stopped at {gb(self.max_b)}. If "
                    "it keeps growing, look for a memory leak in the tests."
                )
        # Forget argv of processes that are gone (pids get reused).
        for pid in [p for p in self.argv_cache if not self.table.alive(p)]:
            del self.argv_cache[pid]
        return sum(1 for r in runs if r not in self.stopped)

    def _stop(self, tree: list[int], kill, sleep) -> None:
        for pid in tree:
            try:
                kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = self.grace
        while deadline > 0 and any(self.table.alive(p) for p in tree):
            sleep(0.25)
            deadline -= 0.25
        for pid in tree:
            try:
                kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def short(cmd: str, n: int = 80) -> str:
    cmd = re.sub(r"\S*/(?=python[0-9.]*\b|Python\b)", "", cmd)
    return cmd if len(cmd) <= n else cmd[: n - 1] + "…"


# ------------------------------------------------------------------ files
def note_path(anchor: int) -> str:
    return os.path.join(STATE_DIR, f"notes-{anchor}.txt")


def ping_path(anchor: int) -> str:
    return os.path.join(STATE_DIR, f"ping-{anchor}")


def write_notes(anchor: int, notes: list[str]) -> None:
    if not notes:
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(note_path(anchor), "a", encoding="utf-8") as fh:
        for n in notes:
            fh.write(n.replace("\n", " ") + "\n")
    notes.clear()


def record(events: list[tuple[str, int, int, float]]) -> None:
    """Telemetry for agentprof (best effort, never blocks the watchdog)."""
    for decision, _pid, total, limit_gb in events:
        try:
            subprocess.run(
                [
                    "agentprof",
                    "gate",
                    "--reason",
                    "other",
                    "--source",
                    "pytest-watchdog",
                    "--running",
                    str(int(total / GIB)),
                    "--limit",
                    str(int(limit_gb)),
                    "--decision",
                    decision,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass
    events.clear()


def main(args: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--anchor", type=int, help="Claude Code process to watch under")
    ap.add_argument(
        "--machine-total",
        action="store_true",
        help="print the combined footprint (bytes) of all pytest runs on this machine and exit",
    )
    ap.add_argument("--max-gb", type=float, default=float(os.environ.get("PYTEST_WATCHDOG_MAX_GB", 8)))
    ap.add_argument("--warn-gb", type=float, default=float(os.environ.get("PYTEST_WATCHDOG_WARN_GB", 4)))
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--grace", type=float, default=5.0)
    ap.add_argument("--idle", type=float, default=90.0, help="exit after this long with no run")
    a = ap.parse_args(args)
    if a.machine_total:
        print(machine_total(ProcTable()))
        return 0
    if a.anchor is None:
        ap.error("--anchor is required")

    os.makedirs(STATE_DIR, exist_ok=True)
    # Held open for the whole run: the flock is what makes this one watchdog per session.
    lock = open(os.path.join(STATE_DIR, f"lock-{a.anchor}"), "w")  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # a watchdog for this session is already running; the ping keeps it alive
    dog = Watchdog(ProcTable(), a.anchor, max_gb=a.max_gb, warn_gb=a.warn_gb, grace=a.grace)
    idle_since = time.monotonic()
    while alive(a.anchor):
        active = dog.step()
        write_notes(a.anchor, dog.notes)
        record(dog.events)
        if active:
            idle_since = time.monotonic()
        else:
            try:
                pinged = time.time() - os.path.getmtime(ping_path(a.anchor)) < a.idle
            except OSError:
                pinged = False
            if not pinged and time.monotonic() - idle_since >= a.idle:
                break
        time.sleep(a.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
