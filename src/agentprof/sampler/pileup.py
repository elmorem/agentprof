"""Early warning for many copies of one program piling up.

On 2026-12-05 and 2026-12-07 the Azure CLI stopped finishing: about five new ``az`` processes
started every minute and none ended, until ~300 of them (~376 MB each, 68 GB of swap) made the
Mac panic (12-05) or macOS's memory killer ended them (12-07). No single process was large, so
runaway detection (one process tree growing) never fired, and the process rows said only
"Python", not which program it was.

This watcher counts the user's processes by name on every walk. A name's *baseline* is the
lowest of its per-minute peak counts over the last ``window_min`` minutes, so a large but steady
crowd (one helper per open editor or agent session) never alerts and a dip of a few seconds does
not pin it low. A *pile-up* needs all of:

* at least ``growth`` more copies than the baseline;
* at least ``growth`` copies older than ``min_age_s``: stuck processes are ones that do not
  end, so short bursts (a parallel build, test workers) never count;
* the extra copies averaging at least ``min_copy_mb`` and together at least ``min_total_gb``.

When one fires the watcher freezes the baseline (a pile that stops growing must not become the
new normal), reads the argv of a sample of copies, and returns a warning naming the commands:
only command words, never values (see ``command_label``). Another warning follows each time the
pile grows by ``renotify_factor``; it clears after the count has stayed near the frozen baseline
for ``CLEAR_AFTER_WALKS`` complete walks, and the same name does not warn again for
``window_min`` unless it passes its previous peak. Partial walks (the time budget cut them
short) undercount, so they can raise a warning but never move a baseline or clear one.

``observe`` changes state before the events are stored; the collector calls ``commit()`` after
its transaction commits and ``rollback()`` if it did not, so a lost warning is raised again.
State lives in memory only; after a collector restart the baseline starts again, and warnings
are held back for the first ``window_min / 3`` minutes while it fills.
"""

from __future__ import annotations

import copy
import os
import re
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from agentprof.config import PileupConfig
from agentprof.redact import _OPAQUE_RE, _SECRET_ASSIGN_RE, _TOKEN_SHAPES_RE
from agentprof.sampler.procs import ProcRecord

GIB = 1024**3
MB = 1024**2
# Fixed log messages: the report groups collector-log warnings by message, so numbers go in detail.
MESSAGES = {
    "warn": "process pile-up",
    "worse": "process pile-up still growing",
    "clear": "process pile-up cleared",
}
LOG_KEYS = ("kind", "name", "count", "baseline", "total_u64", "since_utc", "commands", "parents")
CLEAR_AFTER_WALKS = 6  # one low reading (a brief dip) does not end a pile-up
_LABEL_SAMPLE = 50  # copies whose argv is read per event ...
_LABEL_BUDGET_S = 0.2  # ... for at most this long (their pages may be swapped out)
_LABEL_MIN_SHARE = 0.1  # a label must cover this share of the sample (and >= 3 copies)

# Programs whose next words are subcommands (`az monitor log-analytics query`, `git push`).
# For anything else only the program (and script or module) name is kept: positional words of
# other programs are values (search terms, hosts, file names).
_SUBCOMMAND_PROGRAMS = frozenset(
    {
        "az", "azure.cli", "git", "gh", "docker", "kubectl", "helm", "terraform", "npm", "npx",
        "pnpm", "yarn", "uv", "uvx", "pip", "pip3", "cargo", "go", "brew", "dotnet", "make",
        "gcloud", "aws", "pytest", "ruff", "mypy", "alembic", "django-admin", "manage.py",
    }
)  # fmt: skip
_INTERPRETER_RE = re.compile(r"^(?:[Pp]ython[\d.]*|node|ruby|perl[\d.]*|bash|zsh|sh)$")
_PYTHON_RE = re.compile(r"^[Pp]ython[\d.]*$")
_PROGRAM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,63}$")  # macOS app names have spaces
_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,4}$")
_SCRIPT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,39}\.(?:py|js|mjs|cjs|ts|rb|pl|sh)$")
_SUBCOMMAND_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")


def _safe(word: str) -> bool:
    return not (
        _TOKEN_SHAPES_RE.search(word) or _SECRET_ASSIGN_RE.search(word) or _OPAQUE_RE.search(word)
    )


def command_label(argv: list[str] | None) -> str:
    """The command words of a process, never its values.

    Program name; for interpreters the ``-m module`` or script file name (``-c``/``-e`` code is
    dropped); for programs with subcommands (``az``, ``git``, ``docker``...) up to four following
    lowercase words, stopping at the first option, path, value or token.
    """
    if not argv:
        return "?"
    prog = os.path.basename(argv[0])
    if not _PROGRAM_RE.match(prog) or not _safe(prog):
        return "?"
    out = [prog]
    rest = argv[1:]
    head = prog
    if _INTERPRETER_RE.match(prog):
        i = 0
        while i < len(rest) and rest[i].startswith("-") and rest[i] != "-":
            flag = rest[i]
            if not flag.startswith("--") and ("c" in flag[1:] or "e" in flag[1:]):
                return f"{prog} -c"  # inline code: never kept
            if _PYTHON_RE.match(prog) and re.match(r"^-[A-Za-z]*m$", flag):
                mod = rest[i + 1] if i + 1 < len(rest) else ""
                if not _MODULE_RE.match(mod):
                    return prog
                out.append(f"-m {mod}")
                head = mod
                i += 2
                break
            if flag in ("-W", "-X", "-I", "-r") and i + 1 < len(rest):
                i += 2  # flags whose value is the next word
                continue
            i += 1
        else:
            if i < len(rest):
                script = os.path.basename(rest[i])
                if not _SCRIPT_RE.match(script):
                    return " ".join(out)
                out.append(script)
                head = script
                i += 1
        rest = rest[i:]
    if head not in _SUBCOMMAND_PROGRAMS:
        return " ".join(out)
    for word in rest[:4]:
        if not _SUBCOMMAND_RE.match(word) or not _safe(word):
            break
        out.append(word)
    return " ".join(out)


@dataclass
class _Name:
    minutes: deque = field(default_factory=deque)  # (minute index, peak count in that minute)
    alerted: int = 0  # count at the last warn/worse event; 0 = not piled up
    base: int = 0  # baseline frozen when the warning fired
    peak: int = 0  # highest count of the current or last pile
    since_utc: str | None = None
    low_walks: int = 0  # consecutive complete walks back near the frozen baseline
    quiet_until: int = -1  # minute index before which this name does not warn again


class PileupWatch:
    def __init__(
        self,
        cfg: PileupConfig,
        cmdline_fn: Callable[[int], list[str] | None],
        *,
        labels: bool = True,
        now_fn: Callable[[], float] = time.monotonic,
        wall_fn: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.cmdline_fn = cmdline_fn
        self.labels = labels  # False (privacy.argv_level = "none"): the name only
        self.now_fn = now_fn
        self.wall_fn = wall_fn
        self.state: dict[str, _Name] = {}
        self._walks = 0  # a name first seen after the first walk had 0 copies before it
        self._start_minute: int | None = None
        self._undo: dict[str, _Name] | None = None

    def observe(
        self,
        ts_utc: str,
        mono_s: float,
        recs: Iterable[ProcRecord],
        *,
        partial: bool = False,
    ) -> list[dict]:
        """Feed the user's processes from one walk; returns events to log.

        ``partial``: the walk was cut short, so counts are a lower bound: warnings only.
        Call ``commit()`` once the events are stored, or ``rollback()`` if they were not.
        """
        cfg = self.cfg
        if self._undo is None:
            self._undo = copy.deepcopy(self.state)
        minute = int(mono_s // 60)
        if self._start_minute is None:
            self._start_minute = minute
        warming = minute - self._start_minute < cfg.window_min / 3
        old_ns = int((self.wall_fn() - cfg.min_age_s) * 1e9)
        counts: Counter[str] = Counter()
        old: Counter[str] = Counter()
        sizes: Counter[str] = Counter()
        members: dict[str, list[ProcRecord]] = {}
        for r in recs:
            counts[r.name] += 1
            sizes[r.name] += r.footprint or 0
            if r.ctime_ns <= old_ns:
                old[r.name] += 1
            members.setdefault(r.name, []).append(r)

        events: list[dict] = []
        for name in set(counts) | set(self.state):
            n = counts.get(name, 0)
            st = self.state.get(name)
            if st is None:
                if partial:
                    continue  # never start a baseline from an undercount
                st = self.state[name] = _Name()
                if self._walks > 0:
                    st.minutes.append((minute - 1, 0))  # absent from every earlier walk
            while st.minutes and st.minutes[0][0] <= minute - cfg.window_min:
                st.minutes.popleft()
            earlier = [c for m, c in st.minutes if m < minute]
            baseline = st.base if st.alerted else min(earlier, default=n)
            if not partial and not st.alerted:  # a pile must not become its own baseline
                if st.minutes and st.minutes[-1][0] == minute:
                    st.minutes[-1] = (minute, max(st.minutes[-1][1], n))
                else:
                    st.minutes.append((minute, n))

            extra = n - baseline
            total = sizes.get(name, 0)
            per_copy = total / n if n else 0
            piled = (
                extra >= cfg.growth
                and old.get(name, 0) >= cfg.growth
                and per_copy >= cfg.min_copy_mb * MB
                and extra * per_copy >= cfg.min_total_gb * GIB
            )
            if not st.alerted:
                if piled and not warming and (minute >= st.quiet_until or n > st.peak):
                    st.alerted, st.base, st.peak, st.since_utc, st.low_walks = (
                        n, baseline, n, ts_utc, 0
                    )  # fmt: skip
                    events.append(self._event("warn", name, n, baseline, total, members, st))
                continue
            st.peak = max(st.peak, n)
            if n >= st.alerted * cfg.renotify_factor:
                st.alerted, st.low_walks = n, 0
                events.append(self._event("worse", name, n, baseline, total, members, st))
            elif partial:
                continue
            elif extra < cfg.growth / 2:
                st.low_walks += 1
                if st.low_walks >= CLEAR_AFTER_WALKS:
                    events.append(self._event("clear", name, n, baseline, total, {}, st))
                    st.alerted, st.since_utc, st.low_walks = 0, None, 0
                    st.quiet_until = minute + int(cfg.window_min)
                    st.minutes.clear()
                    st.minutes.append((minute, n))
            else:
                st.low_walks = 0
        for name in [k for k, st in self.state.items() if not st.alerted and not counts.get(k)]:
            st = self.state[name]
            if all(c == 0 for _, c in st.minutes) and minute >= st.quiet_until:
                del self.state[name]  # gone for a whole window: forget it
        if not partial:
            self._walks += 1
        return events

    def commit(self) -> None:
        self._undo = None

    def rollback(self) -> None:
        """Forget state changes whose events were never stored, so they are raised again."""
        if self._undo is not None:
            self.state, self._undo = self._undo, None

    def snapshot(self) -> list[dict]:
        """Active pile-ups, for the status file."""
        return [
            {"name": k, "count": st.peak, "baseline": st.base, "since_utc": st.since_utc}
            for k, st in sorted(self.state.items())
            if st.alerted
        ]

    def _labels(self, group: list[ProcRecord], name: str) -> list[tuple[str, int]]:
        if not self.labels or not group:
            return [(name, len(group))]
        step = max(1, len(group) // _LABEL_SAMPLE)
        sample = group[::step][:_LABEL_SAMPLE]
        commands: Counter[str] = Counter()
        deadline = self.now_fn() + _LABEL_BUDGET_S
        for r in sample:
            if self.now_fn() > deadline:
                break
            try:
                argv = self.cmdline_fn(r.pid)
            except Exception:
                argv = None
            commands[command_label(argv) if argv else name] += 1
        read = sum(commands.values()) or 1
        floor = max(3, int(read * _LABEL_MIN_SHARE))
        shown: Counter[str] = Counter()
        for cmd, c in commands.items():
            shown[cmd if c >= floor else name] += c  # one-off labels may be values: fold them
        scale = len(group) / read
        return [(cmd, round(c * scale)) for cmd, c in shown.most_common(3)]

    def _event(
        self,
        kind: str,
        name: str,
        n: int,
        baseline: int,
        total: int,
        members: dict[str, list[ProcRecord]],
        st: _Name,
    ) -> dict:
        group = members.get(name, [])
        top = self._labels(group, name) if kind != "clear" else []
        name_of = {r.pid: r.name for recs in members.values() for r in recs}
        parents = Counter(
            name_of.get(r.ppid, "launchd" if r.ppid == 1 else "unknown") for r in group
        )
        gb = round(total / GIB, 1)
        if kind == "clear":
            title = f"{name} pile-up is over"
            message = f"{n} {name} processes now, close to the usual {baseline}."
        else:
            what = ", ".join(f"{c} x {cmd}" for cmd, c in top) or name
            title = f"{n} {name} processes ({gb} GB)"
            message = (
                f"Up from {baseline}"
                + (" and still growing" if kind == "worse" else "")
                + f". Mostly: {what}. Check whether they are stuck."
            )
        return {
            "kind": kind,
            "log_message": MESSAGES[kind],
            "name": name,
            "count": n,
            "baseline": baseline,
            "total_u64": total,
            "since_utc": st.since_utc,
            "commands": [{"command": cmd, "count": c} for cmd, c in top],
            "parents": [{"name": p, "count": c} for p, c in parents.most_common(3)],
            "title": title,
            "message": message,
        }
