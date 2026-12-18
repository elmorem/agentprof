"""Steward: the few actions agentprof takes on its own (docs/plans/2026-12-18-active-management.md).

agentprof observes; the steward is the exception, and it is kept narrow:

* Only actions that are safe to lose: a macOS daemon that launchd restarts at once
  (``fseventsd``), and putting the docker CLI back on the context Mark chose. The Spotlight
  check only reports.
* Each action has a mode in ``[steward]`` settings: ``off``, ``dry-run`` (record and notify what
  it would do) or ``on``; a cooldown; and a daily cap. Dry-run decisions count against the
  cooldown and cap too, so a dry run shows how often the real action would run.
* Every decision is a row in the ``action`` table with the readings that triggered it and the
  settings in force (``agentprof actions``).
* ``agentprof steward off`` writes ``steward.off`` in the data folder, which stops every action
  at once. It is a file, not a setting, so it works even when config.toml is broken.

The collector calls :meth:`Steward.step` once per cycle, after the cycle's transaction has
committed, with that cycle's pressure level, compressor size and daemon-watch snapshot.
Settings are read through ``cfg_fn`` on every step, so a changed setting applies at once.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agentprof import cleanup, paths
from agentprof.config import StewardConfig

GIB = 1024**3
DAY_S = 86400.0
VERIFY_AFTER_S = 60.0
KILLALL = "/usr/bin/killall"  # the exact path the sudoers rule allows
SUDO = "/usr/bin/sudo"
# Test runs that must not lose their Docker connection mid-run.
TEST_RUN_RE = r"(^|[ /])(pytest|py\.test)( |$)|-m pytest|dotnet test|testhost|vstest|jest|vitest"

Runner = Callable[..., subprocess.CompletedProcess]


def off_file() -> Path:
    return paths.home() / "steward.off"


def is_off() -> bool:
    return off_file().exists()


@dataclass
class Decision:
    """One steward decision, recorded as an ``action`` row; ``note`` is an optional banner."""

    name: str
    mode: str
    outcome: str
    reason: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    note: tuple[str, str] | None = None


class Steward:
    def __init__(
        self,
        cfg_fn: Callable[[], StewardConfig],
        *,
        run: Runner | None = None,
        now: Callable[[], float] = time.time,
        docker_config: Path | None = None,
    ) -> None:
        self.cfg_fn = cfg_fn
        self.run = run or _run
        self.now = now
        self.docker_config = docker_config or Path.home() / ".docker" / "config.json"
        self.pressure_since: float | None = None
        # name -> epochs of decisions that count against cooldown and daily cap
        self.history: dict[str, list[float]] = {}
        self.verify: dict | None = None  # a done fseventsd restart waiting for its check
        self.next_docker = 0.0
        self.next_spotlight = 0.0
        self.docker_status: dict = {}
        self.spotlight_status: dict = {}
        self.fseventsd_status: dict = {}

    # ------------------------------------------------------------------ state
    def load_history(self, rows: list[tuple[str, float]]) -> None:
        """Decisions from the action table (name, epoch), so a collector restart keeps the
        cooldowns and daily caps."""
        cutoff = self.now() - DAY_S
        for name, epoch in rows:
            if epoch >= cutoff:
                self.history.setdefault(name, []).append(epoch)
        for times in self.history.values():
            times.sort()

    def _blocked(self, name: str, cooldown_min: float, max_per_day: int) -> str | None:
        now = self.now()
        times = [t for t in self.history.get(name, []) if t >= now - DAY_S]
        self.history[name] = times
        if times and now - times[-1] < cooldown_min * 60:
            return f"cooldown ({int((cooldown_min * 60 - (now - times[-1])) / 60) + 1} min left)"
        if len(times) >= max_per_day:
            return f"daily cap of {max_per_day} reached"
        return None

    def _count(self, name: str) -> None:
        self.history.setdefault(name, []).append(self.now())

    # ------------------------------------------------------------------ the step
    def step(
        self, *, pressure_level: int | None, compressor_bytes: int | None, watch: dict
    ) -> list[Decision]:
        cfg = self.cfg_fn()
        now = self.now()
        if (pressure_level or 0) >= 2:
            if self.pressure_since is None:
                self.pressure_since = now
        else:
            self.pressure_since = None
        out: list[Decision] = []
        verified = self._verify_fseventsd(cfg, pressure_level, compressor_bytes)
        if verified:
            out.append(verified)
        if is_off():
            return out
        for fn in (self._fseventsd, self._docker_context, self._spotlight):
            d = fn(cfg, pressure_level, compressor_bytes, watch)
            if d:
                out.append(d)
        return out

    def snapshot(self) -> dict:
        cfg = self.cfg_fn()
        return {
            "off": is_off(),
            "fseventsd": {"mode": cfg.fseventsd.mode, **self.fseventsd_status},
            "docker_context": {"mode": cfg.docker_context.mode, **self.docker_status},
            "spotlight": {"mode": cfg.spotlight.mode, **self.spotlight_status},
        }

    # ------------------------------------------------------------------ A1 fseventsd
    def _fseventsd(self, cfg: StewardConfig, level, compressor, watch) -> Decision | None:
        a = cfg.fseventsd
        fs = watch.get("fseventsd") or {}
        gb = float(fs.get("gb") or 0) if fs.get("seen") else 0.0
        minutes = (self.now() - self.pressure_since) / 60 if self.pressure_since else 0.0
        self.fseventsd_status = {"gb": gb, "pressure_minutes": round(minutes, 1)}
        if a.mode == "off" or self.verify is not None:
            return None
        if gb < a.over_gb or minutes < a.pressure_minutes:
            return None
        blocked = self._blocked("fseventsd-restart", a.cooldown_min, a.max_per_day)
        if blocked:
            self.fseventsd_status["waiting"] = blocked
            return None
        self._count("fseventsd-restart")
        reason = {
            "gb": gb,
            "pressure_minutes": round(minutes, 1),
            "pressure_level": level,
            "compressor_gb": round((compressor or 0) / GIB, 1),
            "pid": fs.get("pid"),
        }
        settings = asdict(a)
        if a.mode == "dry-run":
            return Decision(
                "fseventsd-restart", "dry-run", "would", reason, settings,
                note=("agentprof would restart fseventsd (dry run)",
                      f"fseventsd holds {gb:g} GB after {minutes:.0f} min of memory pressure. "
                      "Set steward.fseventsd.mode to on to let agentprof do it."),
            )  # fmt: skip
        try:
            r = self.run([SUDO, "-n", KILLALL, "fseventsd"], timeout=15)
            ok, detail = r.returncode == 0, {"rc": r.returncode, "stderr": r.stderr[-300:]}
        except (OSError, subprocess.SubprocessError) as exc:
            ok, detail = False, {"error": repr(exc)[:300]}
        if ok:
            self.verify = {"at": self.now(), "old_pid": fs.get("pid"), "before": reason}
            return Decision(
                "fseventsd-restart", "on", "done", reason, settings, detail,
                note=("agentprof restarted fseventsd",
                      f"It held {gb:g} GB after {minutes:.0f} min of memory pressure; "
                      "macOS starts a fresh one at once."),
            )  # fmt: skip
        return Decision(
            "fseventsd-restart", "on", "failed", reason, settings, detail,
            note=("agentprof could not restart fseventsd",
                  f"It holds {gb:g} GB under memory pressure. Run `sudo killall fseventsd`; "
                  "the sudoers rule for agentprof may be missing."),
        )  # fmt: skip

    def _verify_fseventsd(self, cfg, level, compressor) -> Decision | None:
        v = self.verify
        if v is None or self.now() - v["at"] < VERIFY_AFTER_S:
            return None
        self.verify = None
        pid = self._pid_of("fseventsd")
        fresh = pid is not None and pid != v.get("old_pid")
        result = {
            "new_pid": pid,
            "old_pid": v.get("old_pid"),
            "pressure_level_after": level,
            "compressor_gb_after": round((compressor or 0) / GIB, 1),
            "compressor_gb_before": v["before"].get("compressor_gb"),
        }
        return Decision(
            "fseventsd-restart", "on", "verified" if fresh else "not-verified",
            v["before"], asdict(cfg.fseventsd), result,
            note=None if fresh else (
                "fseventsd did not come back",
                "agentprof restarted it a minute ago and no new fseventsd is running. "
                "Check Activity Monitor; a restart of the Mac brings it back."),
        )  # fmt: skip

    def _pid_of(self, name: str) -> int | None:
        try:
            r = self.run(["/usr/bin/pgrep", "-x", name], timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        pids = [int(p) for p in r.stdout.split() if p.isdigit()]
        return pids[0] if pids else None

    # ------------------------------------------------------------------ A2 docker context
    def current_context(self) -> str:
        """The docker CLI's context, as `docker context show` reports it."""
        env = os.environ.get("DOCKER_CONTEXT")
        if env:
            return env
        try:
            data = json.loads(self.docker_config.read_text())
        except (OSError, ValueError):
            return "default"
        ctx = data.get("currentContext") if isinstance(data, dict) else None
        return ctx if isinstance(ctx, str) and ctx else "default"

    def _docker_context(self, cfg: StewardConfig, *_args) -> Decision | None:
        a = cfg.docker_context
        now = self.now()
        if a.mode == "off":
            self.docker_status = {}
            return None
        if now < self.next_docker:
            return None
        self.next_docker = now + a.check_every_s
        current = self.current_context()
        self.docker_status = {"current": current, "want": a.context}
        if current == a.context:
            return None
        blocked = self._blocked("docker-context", a.cooldown_min, a.max_per_day)
        if blocked:
            self.docker_status["waiting"] = blocked
            return None
        tests = self._test_runs()
        if tests:
            self.docker_status["waiting"] = f"{tests} test run(s) active"
            return None
        docker = cleanup.which("docker")
        if docker is None:
            self.docker_status["waiting"] = "docker CLI not found"
            return None
        try:
            r = self.run(
                [docker, "--context", a.context, "info", "--format", "{{.ServerVersion}}"],
                timeout=10,
            )
            answers = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            answers = False
        if not answers:
            self.docker_status["waiting"] = f"{a.context} not answering"
            return None
        self._count("docker-context")
        reason = {"current": current, "want": a.context}
        settings = asdict(a)
        if a.mode == "dry-run":
            return Decision(
                "docker-context", "dry-run", "would", reason, settings,
                note=("agentprof would switch docker back (dry run)",
                      f"The docker CLI is on {current}; it should be on {a.context}. "
                      "Set steward.docker_context.mode to on to let agentprof do it."),
            )  # fmt: skip
        try:
            r = self.run([docker, "context", "use", a.context], timeout=15)
            ok, detail = r.returncode == 0, {"rc": r.returncode, "stderr": r.stderr[-300:]}
        except (OSError, subprocess.SubprocessError) as exc:
            ok, detail = False, {"error": repr(exc)[:300]}
        if ok:
            self.docker_status["current"] = a.context
        return Decision(
            "docker-context", "on", "done" if ok else "failed", reason, settings, detail,
            note=(f"agentprof switched docker back to {a.context}"
                  if ok else "agentprof could not switch the docker context",
                  f"It was on {current}." if ok else
                  f"Run `docker context use {a.context}`. {detail.get('stderr', '')}".strip()),
        )  # fmt: skip

    def _test_runs(self) -> int:
        try:
            r = self.run(["/usr/bin/pgrep", "-f", TEST_RUN_RE], timeout=5)
        except (OSError, subprocess.SubprocessError):
            return 1  # unknown: assume a test is running and wait
        own = os.getpid()
        return len([p for p in r.stdout.split() if p.isdigit() and int(p) != own])

    # ------------------------------------------------------------------ Spotlight (report only)
    def _spotlight(self, cfg: StewardConfig, *_args) -> Decision | None:
        a = cfg.spotlight
        now = self.now()
        if a.mode == "off":
            self.spotlight_status = {}
            return None
        if now < self.next_spotlight:
            return None
        self.next_spotlight = now + a.check_every_h * 3600
        before = {p for p, s in (self.spotlight_status.get("paths") or {}).items() if s}
        paths_state: dict[str, bool | None] = {}
        for raw in a.exclude:
            path = os.path.expanduser(raw)
            paths_state[raw] = self._indexed(path) if os.path.isdir(path) else None
        self.spotlight_status = {"paths": paths_state, "checked_epoch": now}
        newly = sorted(p for p, s in paths_state.items() if s and p not in before)
        if not newly:
            return None
        return Decision(
            "spotlight-check", "on", "needs-you", {"indexed": newly}, asdict(a),
            note=("Spotlight is indexing " + ", ".join(newly),
                  "Add the folder in System Settings > Spotlight > Search Privacy "
                  "(macOS ignores .metadata_never_index)."),
        )  # fmt: skip

    def _indexed(self, path: str) -> bool | None:
        """True when Spotlight has any item under ``path``; None when it cannot tell."""
        try:
            r = self.run(
                # Every indexed item has a size; a wildcard on the name matches nothing here.
                ["/usr/bin/mdfind", "-onlyin", path, "-count", "kMDItemFSSize >= 0"],
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        m = re.match(r"\s*(\d+)", r.stdout or "")
        if r.returncode != 0 or not m:
            return None
        return int(m.group(1)) > 0


def _run(argv, *, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=cleanup._env(),
        stdin=subprocess.DEVNULL,
    )
