"""Early warning for many copies of one program piling up.

On 2026-12-05 and 2026-12-07 the Azure CLI stopped finishing: about five new ``az`` processes
started every minute and none ended, until ~300 of them (~376 MB each, 68 GB of swap) made the
Mac panic (12-05) or macOS's memory killer ended them (12-07). No single process was large, so
runaway detection (one process tree growing) never fired, and the process rows showed only
"Python", not which program it was.

This watcher counts the user's processes by name on every complete walk. A name's *baseline*
is its lowest count over the last ``window_min`` minutes, so a large but steady crowd (one
helper per open editor or agent session) never alerts. When a name rises at least ``growth``
above its baseline and its copies together reach ``min_total_gb``, it reads the command words
of each copy (``Python -m azure.cli monitor log-analytics query``: never option values, which
may hold secrets) and returns a warning event; the collector logs it and posts a notification.
Another warning follows each time the pile grows by ``renotify_factor``, and an info event when
it is back near its baseline. Nothing here signals a process.

State lives in memory only; after a collector restart the baseline starts again.
"""

from __future__ import annotations

import os
import re
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from agentprof.config import PileupConfig
from agentprof.sampler.procs import ProcRecord

GIB = 1024**3
# Fixed log messages: the report groups collector-log warnings by message, so numbers go in detail.
MESSAGES = {
    "warn": "process pile-up",
    "worse": "process pile-up still growing",
    "clear": "process pile-up cleared",
}
# A word that can name a command or subcommand. Anything else (paths, values, URLs, tokens)
# ends the label, so option values never reach the log.
_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,39}$")
_MAX_WORDS = 4
# Interpreters whose leading flags (`-I`, `-Im module`) come before the command itself.
_INTERPRETER_RE = re.compile(r"^(?:[Pp]ython[\d.]*|node|ruby|perl[\d.]*|bash|zsh|sh)$")
_MAX_READ = 400  # copies whose command line is read per alert


def command_label(argv: list[str] | None) -> str:
    """The command words of a process: program, ``-m module`` or script name, subcommands."""
    if not argv:
        return "?"
    out = [os.path.basename(argv[0]) or "?"]
    rest = argv[1:]
    i = 0
    if rest and rest[0].startswith("-") and not _INTERPRETER_RE.match(out[0]):
        return out[0]  # `grep -r needle`: after an option, words are values (search terms...)
    while i < len(rest) and rest[i].startswith("-") and not rest[i].startswith("--"):
        flag = rest[i]
        if flag == "-c":
            return " ".join([*out, "-c"])
        if flag.endswith("m") and i + 1 < len(rest):  # -m mod, -Im mod, -um mod
            out.append(f"-m {rest[i + 1]}")
            i += 2
            break
        i += 1
    else:
        if i < len(rest) and "/" in rest[i]:  # a script path: its file name only
            out.append(os.path.basename(rest[i]))
            i += 1
    for word in rest[i : i + _MAX_WORDS]:
        if not _WORD_RE.match(word):
            break
        out.append(word)
    return " ".join(out)


@dataclass
class _Name:
    minutes: deque = field(default_factory=deque)  # (minute index, lowest count in it)
    alerted: int = 0  # count at the last warn/worse event; 0 = not piled up
    since_utc: str | None = None
    low_walks: int = 0  # consecutive walks back near the baseline while piled up


CLEAR_AFTER_WALKS = 6  # one low reading (a partial walk, a brief dip) does not end a pile-up


class PileupWatch:
    def __init__(
        self,
        cfg: PileupConfig,
        cmdline_fn: Callable[[int], list[str] | None],
    ) -> None:
        self.cfg = cfg
        self.cmdline_fn = cmdline_fn
        self.state: dict[str, _Name] = {}
        self._walks = 0  # a name first seen after the first walk had 0 copies before it

    def observe(self, ts_utc: str, mono_s: float, recs: Iterable[ProcRecord]) -> list[dict]:
        """Feed the user's processes from one *complete* walk; returns events to log."""
        cfg = self.cfg
        minute = int(mono_s // 60)
        counts: Counter[str] = Counter()
        sizes: Counter[str] = Counter()
        members: dict[str, list[ProcRecord]] = {}
        name_of: dict[int, str] = {}
        for r in recs:
            name_of[r.pid] = r.name
            counts[r.name] += 1
            sizes[r.name] += r.footprint or 0
            members.setdefault(r.name, []).append(r)

        events: list[dict] = []
        oldest = minute - int(cfg.window_min)
        for name in set(counts) | set(self.state):
            n = counts.get(name, 0)
            st = self.state.get(name)
            if st is None:
                st = self.state[name] = _Name()
                if self._walks > 0:
                    st.minutes.append((minute, 0))  # absent from every earlier walk
            while st.minutes and st.minutes[0][0] < oldest:
                st.minutes.popleft()
            baseline = min((c for _, c in st.minutes), default=n)
            if st.minutes and st.minutes[-1][0] == minute:
                st.minutes[-1] = (minute, min(st.minutes[-1][1], n))
            else:
                st.minutes.append((minute, n))

            total = sizes.get(name, 0)
            piled = n - baseline >= cfg.growth and total >= cfg.min_total_gb * GIB
            if not st.alerted and piled:
                st.alerted, st.since_utc = n, ts_utc
                events.append(
                    self._event("warn", name, n, baseline, total, members[name], st, name_of)
                )
            elif st.alerted and n >= st.alerted * cfg.renotify_factor:
                st.alerted = n
                events.append(
                    self._event("worse", name, n, baseline, total, members[name], st, name_of)
                )
            elif st.alerted and n - baseline < cfg.growth / 2:
                st.low_walks += 1
                if st.low_walks >= CLEAR_AFTER_WALKS:
                    events.append(self._event("clear", name, n, baseline, total, [], st, name_of))
                    st.alerted, st.since_utc, st.low_walks = 0, None, 0
            if st.alerted and n - baseline >= cfg.growth / 2:
                st.low_walks = 0
            if n == 0 and not st.alerted and all(c == 0 for _, c in st.minutes):
                del self.state[name]  # gone for a whole window: forget it
        self._walks += 1
        return events

    def _event(
        self,
        kind: str,
        name: str,
        n: int,
        baseline: int,
        total: int,
        members: list[ProcRecord],
        st: _Name,
        name_of: dict[int, str],
    ) -> dict:
        commands: Counter[str] = Counter()
        parents: Counter[str] = Counter()
        for r in members[:_MAX_READ]:
            try:
                argv = self.cmdline_fn(r.pid)
            except Exception:
                argv = None
            commands[command_label(argv) if argv else name] += 1
            parents[name_of.get(r.ppid, "launchd" if r.ppid == 1 else "other user")] += 1
        top = commands.most_common(3)
        gb = round(total / GIB, 1)
        if kind == "clear":
            title = f"{name} pile-up is over"
            message = f"{n} {name} processes now, close to the usual {baseline}."
        else:
            what = ", ".join(f"{c} × {cmd}" for cmd, c in top) or name
            title = f"{n} {name} processes ({gb} GB)"
            message = (
                f"Up from {baseline} in the last {self.cfg.window_min:.0f} min"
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
