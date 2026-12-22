"""Steward: the few actions agentprof takes on its own (docs/plans/2026-12-18-active-management.md).

agentprof observes; the steward is the exception, and it is kept narrow:

* Only actions that are safe to lose: a macOS daemon that launchd restarts at once
  (``fseventsd``), and putting the docker CLI back on the context Mark chose. The Spotlight
  check only reports.
* Each action has a mode in ``[steward]`` settings: ``off``, ``dry-run`` (record and notify what
  it would do) or ``on``; a cooldown; and a daily cap. Cooldowns and caps are counted per mode,
  so a week of dry run shows how often the real action would run without delaying it once it
  is switched on.
* Every decision is a row in the ``action`` table with the readings that triggered it and the
  settings in force (``agentprof actions``). A later check of an action shares its ``run_id``.
* ``agentprof steward off`` writes ``steward.off`` in the data folder, which stops every action
  at once. It is a file, not a setting, so it works even when config.toml is broken.

Shape. Each action is an :class:`Action`. The collector calls :meth:`Steward.step` once per
cycle, after the cycle's transaction has committed. ``step`` runs on the collector thread and
only does cheap work: it updates the memory-pressure timer, collects the results of jobs that
finished, and asks each action to ``plan``. Anything that runs a command (a probe or an effect)
is a job for one worker thread, so a slow command never delays a sample. The worker never
touches the database: results come back to the collector, which records them. Settings are
read through ``cfg_fn`` on every step, so a changed setting applies at once.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agentprof import clock, dockerctx, paths, procenv
from agentprof.config import StewardConfig

GIB = 1024**3
DAY_S = 86400.0
VERIFY_AFTER_S = 60.0
PRESSURE_RESET_S = 60.0  # pressure must stay below warning this long to end a spell
NOTE_MIN_GAP_S = 600.0  # at most one routine banner per action per 10 minutes
URGENT = ("failed", "not-verified", "needs-you")  # banners that always go out
RETRY_AFTER_ERROR_S = 300.0  # a job that raised is not planned again for 5 minutes
SPOTLIGHT_FIRST_DELAY_S = 600.0  # first Spotlight check 10 minutes after start
DOCKER_MAX_BACKOFF_S = 1800.0
KILLALL = "/usr/bin/killall"  # the exact path the sudoers rule allows
SUDO = "/usr/bin/sudo"
# Test runs that must not lose their Docker connection mid-run.
TEST_RUN_RE = (
    r"(^|[ /])(pytest|py\.test)( |$)|-m pytest|dotnet test|testhost|vstest|jest|vitest"
    r"|manage\.py test|go test|cargo test|make test|run_tests"
)
COUNTED = ("would", "done", "failed")  # outcomes that use up cooldown and cap

Runner = Callable[..., subprocess.CompletedProcess]


def off_file() -> Path:
    return paths.home() / "steward.off"


def is_off() -> bool:
    return off_file().exists()


# ---------------------------------------------------------------------------- data
@dataclass
class StepContext:
    """What one collector cycle knows, handed to every action's ``plan``."""

    pressure_level: int | None
    compressor_bytes: int | None
    daemons: dict  # DaemonWatch.snapshot()
    daemons_age_s: float | None  # since the daemon watch last had a good reading; None: never
    gap: bool = False  # the cycle followed a sampling gap (sleep, a stall, a clock jump)


@dataclass
class Decision:
    """One steward decision, recorded as an ``action`` row; ``note`` is an optional banner."""

    name: str
    mode: str
    outcome: str
    reason: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    target: str = ""
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    duration_ms: int | None = None
    note: tuple[str, str] | None = None


@dataclass
class JobResult:
    decisions: list[Decision] = field(default_factory=list)
    info: dict = field(default_factory=dict)  # for the action's own state (on_result)


Job = Callable[[], JobResult]


# ---------------------------------------------------------------------------- executors
class ThreadExecutor:
    """One daemon worker thread; jobs run in order, results wait for :meth:`drain`."""

    def __init__(self) -> None:
        self._jobs: queue.Queue = queue.Queue()
        self._done: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None

    def submit(self, name: str, job: Job) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._work, name="agentprof-steward", daemon=True
            )
            self._thread.start()
        self._jobs.put((name, job))

    def _work(self) -> None:
        while True:
            name, job = self._jobs.get()
            try:
                self._done.put((name, job()))
            except BaseException as exc:  # reported by the collector; the worker keeps going
                self._done.put((name, exc))

    def drain(self) -> list[tuple[str, JobResult | BaseException]]:
        out = []
        while True:
            try:
                out.append(self._done.get_nowait())
            except queue.Empty:
                return out


class SyncExecutor:
    """Runs each job at once (tests, and anything that must be deterministic)."""

    def __init__(self) -> None:
        self._done: list = []

    def submit(self, name: str, job: Job) -> None:
        try:
            self._done.append((name, job()))
        except Exception as exc:
            self._done.append((name, exc))

    def drain(self) -> list:
        out, self._done = self._done, []
        return out


# ---------------------------------------------------------------------------- the steward
class Steward:
    def __init__(
        self,
        cfg_fn: Callable[[], StewardConfig],
        *,
        run: Runner | None = None,
        now: Callable[[], float] = time.time,
        awake: Callable[[], float] | None = None,
        executor=None,
        docker_config: Path | None = None,
    ) -> None:
        self.cfg_fn = cfg_fn
        self.run = run or procenv.run
        self.now = now
        self.awake = awake or (lambda: clock.awake_now() / 1e9)
        self.executor = executor or ThreadExecutor()
        self.actions: list[Action] = [
            FseventsdRestart(),
            DockerContext(docker_config),
            SpotlightCheck(),
            CompilerServers(),
            DockerBox(),
            HungTests(),
        ]
        self._inflight: set[str] = set()
        # (name, mode, target) -> epochs of counted decisions
        self.history: dict[tuple[str, str, str], list[float]] = {}
        self._last_note: dict[str, float] = {}
        self._retry_after: dict[str, float] = {}  # action name -> epoch, after a failed job
        self._spell_start: float | None = None  # awake seconds
        self._below_since: float | None = None
        self.errors: list[str] = []  # failed jobs since the last step, for the collector log

    # ------------------------------------------------------------------ pressure
    def _track_pressure(self, ctx: StepContext) -> None:
        t = self.awake()
        if ctx.gap:
            # A gap (sleep, a stall) is not evidence of sustained pressure: start over.
            self._spell_start = self._below_since = None
        if (ctx.pressure_level or 0) >= 2:
            self._below_since = None
            if self._spell_start is None:
                self._spell_start = t
        elif self._spell_start is not None:
            if self._below_since is None:
                self._below_since = t
            elif t - self._below_since >= PRESSURE_RESET_S:
                self._spell_start = self._below_since = None

    def pressure_minutes(self) -> float:
        if self._spell_start is None or self._below_since is not None:
            return 0.0
        return (self.awake() - self._spell_start) / 60

    # ------------------------------------------------------------------ cooldown and cap
    def load_history(self, rows: list[dict]) -> None:
        """Action rows from the last day (``name, mode, target, outcome, epoch, run_id,
        reason``), so a collector restart keeps cooldowns, caps and a pending check."""
        cutoff = self.now() - DAY_S
        for r in rows:
            if r["outcome"] in COUNTED and r["epoch"] >= cutoff:
                self.history.setdefault((r["name"], r["mode"], r["target"]), []).append(r["epoch"])
        for times in self.history.values():
            times.sort()
        for a in self.actions:
            a.restore(self, rows)

    def blocked(
        self, name: str, mode: str, cooldown_min: float, cap: int, target: str = ""
    ) -> str | None:
        now = self.now()
        key = (name, mode, target)
        times = [t for t in self.history.get(key, []) if t >= now - DAY_S]
        self.history[key] = times
        if times and now - times[-1] < cooldown_min * 60:
            return f"cooldown ({int((cooldown_min * 60 - (now - times[-1])) / 60) + 1} min left)"
        if len(times) >= cap:
            return f"daily cap of {cap} reached"
        return None

    # ------------------------------------------------------------------ the step
    def step(self, ctx: StepContext) -> list[Decision]:
        cfg = self.cfg_fn()
        self._track_pressure(ctx)
        out: list[Decision] = []
        for name, res in self.executor.drain():
            self._inflight.discard(name)
            action = self._action(name)
            if isinstance(res, BaseException):
                self.errors.append(f"{name}: {res!r}"[:300])
                self._retry_after[name] = self.now() + RETRY_AFTER_ERROR_S
                action.on_error(self)
                continue
            for d in res.decisions:
                if d.outcome == "done" and action.verify_after_s is not None:
                    action.arm_verify(self, d)
                if d.outcome in COUNTED:
                    self.history.setdefault((d.name, d.mode, d.target), []).append(self.now())
                routine = d.outcome not in URGENT
                if (
                    d.note
                    and routine
                    and self.now() - self._last_note.get(d.name, -1e18) < NOTE_MIN_GAP_S
                ):
                    d.note = None  # recorded, but no second routine banner within 10 minutes
                if d.note and routine:
                    self._last_note[d.name] = self.now()
            action.on_result(self, res)
            out.extend(res.decisions)
        off = is_off()
        for action in self.actions:
            if action.name in self._inflight or self.now() < self._retry_after.get(action.name, 0):
                continue
            if action.verify is not None:
                job = action.due_verify(self, cfg, ctx)  # nothing else until it is checked
            else:
                job = action.plan(self, cfg, ctx, off=off)
            if job is not None:
                self._inflight.add(action.name)
                self.executor.submit(action.name, job)
        return out

    def _action(self, name: str) -> Action:
        return next(a for a in self.actions if a.name == name)

    def snapshot(self) -> dict:
        cfg = self.cfg_fn()
        out = {"off": is_off(), "pressure_minutes": round(self.pressure_minutes(), 1)}
        for a in self.actions:
            out[a.key] = {"mode": a.settings(cfg).mode, **a.status}
        return out


# ---------------------------------------------------------------------------- actions
class Action:
    """One kind of action. ``plan`` runs on the collector thread and must be cheap: it reads
    the context and its own state and returns a job (or None). Jobs run on the worker and
    return a :class:`JobResult`; ``on_result`` then updates the action's state on the
    collector thread."""

    name = ""
    key = ""  # its table under [steward]
    # Actions that check their own effect: seconds after a "done" decision, and how long a
    # collector restart may come between them and the check still be made.
    verify_after_s: float | None = None
    VERIFY_RESTORE_S = 600.0

    def __init__(self) -> None:
        self.status: dict = {}
        self.verify: dict | None = None  # a "done" waiting for its check

    def due_verify(self, sw: Steward, cfg: StewardConfig, ctx: StepContext) -> Job | None:
        """The check of a done action, once it is due. Read-only, so it runs even when the
        action is off or the kill switch is set."""
        v = self.verify
        if v is None or self.verify_after_s is None or sw.now() - v["at"] < self.verify_after_s:
            return None
        self.verify = None
        return self.verify_job(sw, cfg, ctx, v)

    def verify_job(self, sw: Steward, cfg: StewardConfig, ctx: StepContext, v: dict) -> Job:
        raise NotImplementedError

    def arm_verify(self, sw: Steward, d: Decision, at: float | None = None) -> None:
        self.verify = {"at": sw.now() if at is None else at, "run_id": d.run_id,
                       "before": d.reason, "target": d.target}  # fmt: skip

    def settings(self, cfg: StewardConfig):
        return getattr(cfg, self.key)

    def plan(self, sw: Steward, cfg: StewardConfig, ctx: StepContext, *, off: bool) -> Job | None:
        raise NotImplementedError

    def on_result(self, sw: Steward, res: JobResult) -> None:
        pass

    def on_error(self, sw: Steward) -> None:
        pass

    def restore(self, sw: Steward, rows: list[dict]) -> None:
        """An action done shortly before a collector restart still gets its check."""
        if self.verify_after_s is None:
            return
        checked = {r["run_id"] for r in rows if r["outcome"] in ("verified", "not-verified")}
        for r in sorted(rows, key=lambda r: r["epoch"]):
            if (r["name"] == self.name and r["outcome"] == "done" and r["run_id"] not in checked
                    and sw.now() - r["epoch"] < self.VERIFY_RESTORE_S):  # fmt: skip
                d = Decision(self.name, r["mode"], "done", r["reason"], target=r.get("target", ""),
                             run_id=r["run_id"])  # fmt: skip
                self.arm_verify(sw, d, at=r["epoch"])


def _timed(argv_run: Callable[[], subprocess.CompletedProcess]) -> tuple[bool, dict, int]:
    t0 = time.monotonic()
    try:
        r = argv_run()
        ok, detail = r.returncode == 0, {"rc": r.returncode, "stderr": (r.stderr or "")[-300:]}
    except (OSError, subprocess.SubprocessError) as exc:
        ok, detail = False, {"error": repr(exc)[:300]}
    return ok, detail, int((time.monotonic() - t0) * 1000)


class FseventsdRestart(Action):
    """Restart fseventsd when it holds ``over_gb`` and memory pressure has been at warning or
    worse for ``pressure_minutes`` (sleep and sampling gaps restart the count). Only a fresh
    reading counts: the daemon watch must have seen it within ``max_reading_age_s``."""

    name = "fseventsd-restart"
    key = "fseventsd"
    max_reading_age_s = 60.0
    verify_after_s = VERIFY_AFTER_S

    def plan(self, sw, cfg, ctx, *, off):
        a = cfg.fseventsd
        fs = ctx.daemons.get("fseventsd") or {}
        fresh = ctx.daemons_age_s is not None and ctx.daemons_age_s <= self.max_reading_age_s
        gb = float(fs.get("gb") or 0) if fs.get("seen") else 0.0
        minutes = sw.pressure_minutes()
        self.status = {"gb": gb, "pressure_minutes": round(minutes, 1)}
        if off or a.mode == "off" or gb < a.over_gb or minutes < a.pressure_minutes:
            return None
        if not fresh:
            self.status["waiting"] = "no fresh fseventsd reading"
            return None
        blocked = sw.blocked(self.name, a.mode, a.cooldown_min, a.max_per_day)
        if blocked:
            self.status["waiting"] = blocked
            return None
        reason = {
            "gb": gb,
            "pressure_minutes": round(minutes, 1),
            "pressure_level": ctx.pressure_level,
            "compressor_gb": round((ctx.compressor_bytes or 0) / GIB, 1),
            "pid": fs.get("pid"),
        }
        settings = asdict(a)
        if a.mode == "dry-run":
            d = Decision(
                self.name, "dry-run", "would", reason, settings,
                note=("agentprof would restart fseventsd (dry run)",
                      f"fseventsd holds {gb:g} GB after {minutes:.0f} min of memory pressure. "
                      "Set steward.fseventsd.mode to on to let agentprof do it."),
            )  # fmt: skip
            return lambda: JobResult([d])

        def job() -> JobResult:
            ok, detail, ms = _timed(lambda: sw.run([SUDO, "-n", KILLALL, "fseventsd"], timeout=15))
            if ok:
                return JobResult([Decision(
                    self.name, "on", "done", reason, settings, detail, duration_ms=ms,
                    note=("agentprof restarted fseventsd",
                          f"It held {gb:g} GB after {minutes:.0f} min of memory pressure; "
                          "macOS starts a fresh one at once."),
                )])  # fmt: skip
            return JobResult([Decision(
                self.name, "on", "failed", reason, settings, detail, duration_ms=ms,
                note=("agentprof could not restart fseventsd",
                      f"It holds {gb:g} GB under memory pressure. Run `sudo killall fseventsd`; "
                      "the sudoers rule for agentprof may be missing."),
            )])  # fmt: skip

        return job

    def verify_job(self, sw, cfg, ctx, v) -> Job:
        settings = asdict(cfg.fseventsd)
        level, compressor = ctx.pressure_level, ctx.compressor_bytes
        old_pid = v["before"].get("pid")

        def job() -> JobResult:
            pid = _pid_of(sw, "fseventsd")
            fresh = pid is not None and pid != old_pid
            result = {
                "new_pid": pid,
                "old_pid": old_pid,
                "pressure_level_after": level,
                "compressor_gb_after": round((compressor or 0) / GIB, 1),
                "compressor_gb_before": v["before"].get("compressor_gb"),
            }
            return JobResult([Decision(
                self.name, "on", "verified" if fresh else "not-verified", v["before"], settings,
                result, run_id=v["run_id"],
                note=None if fresh else (
                    "fseventsd did not come back",
                    "agentprof restarted it a minute ago and no new fseventsd is running. "
                    "Check Activity Monitor; a restart of the Mac brings it back."),
            )])  # fmt: skip

        return job


def _pid_of(sw: Steward, name: str) -> int | None:
    try:
        r = sw.run(["/usr/bin/pgrep", "-x", name], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    pids = [int(p) for p in r.stdout.split() if p.isdigit()]
    return pids[0] if pids else None


class DockerContext(Action):
    """Put the docker CLI back on ``context`` when it moved (usually a Docker Desktop launch),
    once that context answers, no test run or docker command is running, and agentprof's own
    environment does not override the context (then switching could never stick)."""

    name = "docker-context"
    key = "docker_context"

    def __init__(self, docker_config: Path | None = None) -> None:
        super().__init__()
        self._config_override = docker_config
        self.next_check = 0.0
        self.backoff = 0.0

    def current(self) -> str:
        """The docker CLI's context as `docker context show` reports it (env aside)."""
        return dockerctx.current_context(self._config_override)

    def plan(self, sw, cfg, ctx, *, off):
        a = cfg.docker_context
        now = sw.now()
        if a.mode == "off":
            self.status = {}
            return None
        if off or now < self.next_check:
            return None
        self.next_check = now + max(a.check_every_s, self.backoff)
        override = [v for v in ("DOCKER_CONTEXT", "DOCKER_HOST") if os.environ.get(v)]
        current = self.current()
        self.status = {"current": current, "want": a.context}
        if override:
            self.status["waiting"] = f"{' and '.join(override)} set in agentprof's environment"
            return None
        if current == a.context:
            self.backoff = 0.0
            return None
        blocked = sw.blocked(self.name, a.mode, a.cooldown_min, a.max_per_day, a.context)
        if blocked:
            self.status["waiting"] = blocked
            return None
        reason = {"current": current, "want": a.context}
        settings = asdict(a)
        mode, want = a.mode, a.context

        def job() -> JobResult:
            busy = _busy_count(sw)
            if busy:
                return JobResult(info={"waiting": busy})
            docker = procenv.which("docker")
            if docker is None:
                return JobResult(info={"waiting": "docker CLI not found"})
            ok, _, _ = _timed(lambda: sw.run(
                [docker, "--context", want, "info", "--format", "{{.ServerVersion}}"], timeout=3))  # fmt: skip
            if not ok:
                return JobResult(info={"waiting": f"{want} not answering", "not_answering": True})
            if mode == "dry-run":
                return JobResult([Decision(
                    self.name, "dry-run", "would", reason, settings, target=want,
                    note=("agentprof would switch docker back (dry run)",
                          f"The docker CLI is on {current}; it should be on {want}. "
                          "Set steward.docker_context.mode to on to let agentprof do it."),
                )])  # fmt: skip
            ok, detail, ms = _timed(lambda: sw.run([docker, "context", "use", want], timeout=15))
            return JobResult([Decision(
                self.name, "on", "done" if ok else "failed", reason, settings, detail,
                target=want, duration_ms=ms,
                note=(f"agentprof switched docker back to {want}" if ok
                      else "agentprof could not switch the docker context",
                      f"It was on {current}." if ok
                      else f"Run `docker context use {want}`. {detail.get('stderr', '')}".strip()),
            )], info={"current": want} if ok else {})  # fmt: skip

        return job

    def on_result(self, sw, res):
        self.status.pop("waiting", None)
        self.status.update({k: v for k, v in res.info.items() if k in ("waiting", "current")})
        if res.info.get("not_answering"):
            # back off while the target is down: 2, 4, 8 ... up to 30 minutes between probes
            a = sw.cfg_fn().docker_context
            self.backoff = min(max(self.backoff * 2, a.check_every_s * 2), DOCKER_MAX_BACKOFF_S)
            self.next_check = sw.now() + self.backoff
        elif res.decisions:
            self.backoff = 0.0


def _busy_count(sw: Steward) -> str | None:
    """Why switching the context now could break someone's work, or None. A check that fails
    counts as busy: when in doubt, wait."""
    try:
        tests = sw.run(["/usr/bin/pgrep", "-f", TEST_RUN_RE], timeout=5)
        cli = sw.run(["/usr/bin/pgrep", "-x", "docker"], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "could not check for test runs"
    if tests.returncode not in (0, 1) or cli.returncode not in (0, 1):
        return "could not check for test runs"
    own = os.getpid()
    n_tests = len([p for p in tests.stdout.split() if p.isdigit() and int(p) != own])
    n_cli = len([p for p in cli.stdout.split() if p.isdigit()])
    if n_tests:
        return f"{n_tests} test run(s) active"
    if n_cli:
        return f"{n_cli} docker command(s) running"
    return None


class SpotlightCheck(Action):
    """Report (never change) whether Spotlight indexes the folders in ``exclude``. macOS 26
    ignores .metadata_never_index; the fix is System Settings > Spotlight > Search Privacy.
    The first check waits 10 minutes after start; a banner only when a folder becomes
    indexed."""

    name = "spotlight-check"
    key = "spotlight"

    def __init__(self) -> None:
        super().__init__()
        self.next_check: float | None = None
        self.indexed: set[str] = set()

    def plan(self, sw, cfg, ctx, *, off):
        a = cfg.spotlight
        now = sw.now()
        if a.mode == "off" or not a.exclude:
            self.status = {}
            return None
        if self.next_check is None:
            self.next_check = now + SPOTLIGHT_FIRST_DELAY_S
        if off or now < self.next_check:
            return None
        self.next_check = now + a.check_every_h * 3600
        folders, before, settings = list(a.exclude), set(self.indexed), asdict(a)

        def job() -> JobResult:
            state: dict[str, bool | None] = {}
            for raw in folders:
                path = os.path.expanduser(raw)
                state[raw] = _indexed(sw, path) if os.path.isdir(path) else None
            newly = sorted(p for p, s in state.items() if s and p not in before)
            decisions = [
                Decision(
                    self.name,
                    "on",
                    "needs-you",
                    {"indexed": [p]},
                    settings,
                    target=p,
                    note=(
                        f"Spotlight is indexing {p}",
                        "Add the folder in System Settings > Spotlight > Search Privacy "
                        "(macOS ignores .metadata_never_index).",
                    ),
                )
                for p in newly
            ]
            return JobResult(decisions, info={"paths": state})

        return job

    def on_result(self, sw, res):
        state = res.info.get("paths") or {}
        self.indexed = {p for p, s in state.items() if s}
        self.status = {"paths": state, "checked_epoch": sw.now()}


def _indexed(sw: Steward, path: str) -> bool | None:
    """True when Spotlight has any item under ``path``; None when it cannot tell. Every
    indexed item has a size; a wildcard on the name matches nothing on macOS 26."""
    try:
        r = sw.run(["/usr/bin/mdfind", "-onlyin", path, "-count", "kMDItemFSSize >= 0"], timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"\s*(\d+)", r.stdout or "")
    if r.returncode != 0 or not m:
        return None
    return int(m.group(1)) > 0


# ---------------------------------------------------------------------------- compiler servers
# Work that may be using a compiler server or MSBuild node right now. A build's own MSBuild
# (MSBuild.dll without /nodemode:) counts; reusable nodes do not. `dotnet run` counts only
# while it is young (its build phase): a long-running service started with it is not a build.
BUILD_RE = re.compile(
    r"\bdotnet(\.exe)? (build|test|publish|pack|msbuild|restore|clean|format|ef|vstest|watch)\b"
    r"|/(csc|vbc)\.dll\b|MSBuild\.dll(?!.*/nodemode:)|BuildHost|OmniSharp|JetBrains\.Rider",
    re.IGNORECASE,
)
RUN_RE = re.compile(r"\bdotnet(\.exe)? run\b")
RUN_BUILD_S = 600.0
_SDK_RE = re.compile(r"^(/.+)/sdk/([^/]+)/")


def server_kind(cmdline: list[str]) -> str | None:
    """ "vbcscompiler", "msbuild" (a reusable node) or None, from the program and its first
    argument only: a shell or editor whose command line merely mentions the name is not one.
    The compiler server runs as `dotnet .../VBCSCompiler.dll` or as its apphost
    `.../VBCSCompiler`."""
    if not cmdline:
        return None
    exe = os.path.basename(cmdline[0])
    first = cmdline[1] if len(cmdline) > 1 else ""
    if exe == "VBCSCompiler" or (exe == "dotnet" and first.endswith("/VBCSCompiler.dll")):
        return "vbcscompiler"
    if (
        exe == "dotnet"
        and first.endswith("/MSBuild.dll")
        and any(a.lower().startswith("/nodemode:") for a in cmdline[2:])
    ):
        return "msbuild"
    return None


def _sdk_of(cmdline: list[str]) -> tuple[str | None, str | None]:
    """(dotnet root, SDK version) from a server's VBCSCompiler(.dll) / MSBuild.dll path."""
    for arg in cmdline[:2]:
        if arg.endswith(("/VBCSCompiler.dll", "/VBCSCompiler", "/MSBuild.dll")):
            m = _SDK_RE.match(arg)
            if m:
                return m.group(1), m.group(2)
    return None, None


def scan_build_servers() -> dict:
    """Own-user compiler servers and MSBuild nodes, and how many builds are running.
    ``{"servers": [{pid, started, kind, gb, cpu_s, root, sdk}], "builds": n}``."""
    import psutil

    from agentprof.sampler.footprint import phys_footprint

    uid, now = os.getuid(), time.time()
    servers, builds = [], 0
    for p in psutil.process_iter(["pid", "uids", "cmdline", "cpu_times", "create_time"]):
        try:
            info = p.info
            if not info["uids"] or info["uids"].real != uid or not info["cmdline"]:
                continue
            cmd = " ".join(info["cmdline"])
            kind = server_kind(info["cmdline"])
            if kind is None:
                if BUILD_RE.search(cmd) or (
                    RUN_RE.search(cmd) and now - (info["create_time"] or now) < RUN_BUILD_S
                ):
                    builds += 1
                continue
            root, sdk = _sdk_of(info["cmdline"])
            cpu = info["cpu_times"]
            servers.append({
                "pid": info["pid"], "started": info["create_time"], "kind": kind,
                "gb": round((phys_footprint(info["pid"]) or 0) / GIB, 2),
                "cpu_s": round((cpu.user + cpu.system) if cpu else 0.0, 1),
                "root": root, "sdk": sdk,
            })  # fmt: skip
        except (psutil.Error, OSError):
            continue
    return {"servers": servers, "builds": builds}


class CompilerServers(Action):
    """Shut down idle compiler servers and MSBuild nodes (see CompilerServersAction).

    Idle: CPU time has not moved since the quiet stretch began, for ``idle_minutes``. Nothing
    is shut down while any build, test, restore or IDE build host runs. `dotnet build-server
    shutdown` reaches every server of that SDK, not only the idle ones; a server still
    finishing a compile completes it first and a busy MSBuild node refuses, so the cost for
    anything missed is a cold next build, not a failed one. It runs with the SDK's own
    `dotnet` and a global.json pinning that SDK, so it reaches the right servers."""

    name = "compiler-servers"
    key = "compiler_servers"
    verify_after_s = 30.0

    def __init__(self, scan: Callable[[], dict] | None = None) -> None:
        super().__init__()
        self.scan = scan or scan_build_servers
        self.next_check = 0.0
        # (pid, started) -> (cpu seconds when the quiet stretch began, its start epoch)
        self.quiet_since: dict[tuple[int, float], tuple[float, float]] = {}

    def plan(self, sw, cfg, ctx, *, off):
        a = cfg.compiler_servers
        now = sw.now()
        if a.mode == "off":
            self.status = {}
            return None
        if now < self.next_check:
            return None
        self.next_check = now + a.check_every_s
        pressure_ok = not a.only_under_pressure or (ctx.pressure_level or 0) >= 2
        blocked = None if off else sw.blocked(self.name, a.mode, a.cooldown_min, a.max_per_day)
        quiet = dict(self.quiet_since)
        settings, mode, level = asdict(a), a.mode, ctx.pressure_level
        may_act = not off and pressure_ok and blocked is None
        why_not = "off" if off else (blocked or "memory pressure is normal")

        def job() -> JobResult:
            seen = self.scan()
            t = sw.now()
            fresh: dict = {}
            idle = []
            for srv in seen["servers"]:
                key = (srv["pid"], srv["started"])
                cpu0, since = quiet.get(key, (srv["cpu_s"], t))
                if abs(srv["cpu_s"] - cpu0) > 0.5:
                    cpu0, since = srv["cpu_s"], t  # it worked: a new quiet stretch starts now
                fresh[key] = (cpu0, since)
                srv["idle_min"] = round((t - since) / 60, 1)
                if srv["gb"] >= a.min_gb and t - since >= a.idle_minutes * 60:
                    idle.append(srv)
            info = {"quiet": fresh, "servers": len(seen["servers"]), "builds": seen["builds"],
                    "idle_gb": round(sum(s["gb"] for s in idle), 1)}  # fmt: skip
            if not idle:
                return JobResult(info=info)
            if seen["builds"]:
                return JobResult(info={**info, "waiting": f"{seen['builds']} build(s) running"})
            if not may_act:
                return JobResult(info={**info, "waiting": why_not})
            groups = sorted({(s["root"], s["sdk"]) for s in idle if s["root"] and s["sdk"]})
            reached = [s for s in seen["servers"] if (s["root"], s["sdk"]) in groups]
            reason = {
                "idle": [{k: s[k] for k in ("pid", "started", "kind", "gb", "idle_min")} for s in idle],
                "reached": [{k: s[k] for k in ("pid", "kind", "gb")} for s in reached],
                "sdks": [f"{root} {sdk}" for root, sdk in groups],
                "gb": info["idle_gb"], "pressure_level": level,
            }  # fmt: skip
            if mode == "dry-run":
                return JobResult([Decision(
                    self.name, "dry-run", "would", reason, settings,
                    note=("agentprof would stop idle compiler servers (dry run)",
                          f"{len(idle)} idle server(s) hold {info['idle_gb']:g} GB. Set "
                          "steward.compiler_servers.mode to on to let agentprof do it."),
                )], info)  # fmt: skip
            results, ok_all, t0 = [], bool(groups), time.monotonic()
            for root, sdk in groups:
                host = os.path.join(root, "dotnet")
                if not os.path.isabs(host) or not os.path.exists(host):
                    results.append({"sdk": sdk, "error": f"no dotnet at {host}"})
                    ok_all = False
                    continue
                with tempfile.TemporaryDirectory(prefix="agentprof-sdk-") as tmp:
                    Path(tmp, "global.json").write_text(
                        json.dumps({"sdk": {"version": sdk, "rollForward": "disable"}})
                    )
                    ok, detail, _ = _timed(lambda h=host, d=tmp: sw.run(
                        [h, "build-server", "shutdown", "--vbcscompiler", "--msbuild"],
                        timeout=60, cwd=d))  # fmt: skip
                results.append({"sdk": sdk, **detail})
                ok_all = ok_all and ok
            if not groups:
                results = [{"error": "could not tell which SDK the servers belong to"}]
            return JobResult([Decision(
                self.name, "on", "done" if ok_all else "failed", reason, settings,
                {"commands": results}, duration_ms=int((time.monotonic() - t0) * 1000),
                note=None if ok_all else ("agentprof could not stop idle compiler servers",
                                          "Run `dotnet build-server shutdown` yourself."),
            )], info)  # fmt: skip

        return job

    def on_result(self, sw, res):
        self.quiet_since = res.info.get("quiet", self.quiet_since)
        self.status = {k: v for k, v in res.info.items()
                       if k in ("servers", "builds", "idle_gb", "waiting")}  # fmt: skip

    def verify_job(self, sw, cfg, ctx, v) -> Job:
        settings = asdict(cfg.compiler_servers)
        meant = {(s["pid"], s["started"]) for s in v["before"].get("idle", [])}

        def job() -> JobResult:
            alive = {(s["pid"], s["started"]) for s in self.scan()["servers"]}
            left = sorted(pid for pid, started in meant & alive)
            return JobResult([Decision(
                self.name, "on", "not-verified" if left else "verified", v["before"], settings,
                {"still_running": left}, run_id=v["run_id"],
                note=("idle compiler servers did not stop",
                      f"{len(left)} still running after `dotnet build-server shutdown`.")
                if left else None,
            )])  # fmt: skip

        return job


# ---------------------------------------------------------------------------- hung test runs
# Between a test run and launchd only these may stand for the run to count as orphaned: shells
# and launchers that exist only to start it. Anything else (an agent, a terminal, tmux, an IDE,
# a CI runner, a program like `go run`) means someone may still be waiting for the result.
# TODO(roles phase 2): move test_runs() into roles.py as a generic process-group view; the
# phase-3 gate should then stop counting orphaned runs as taking a slot.
PASS_THROUGH = frozenset({"sh", "bash", "zsh", "dash", "fish", "login", "uv", "uvx", "make",
                          "gmake", "just", "task", "npm", "pnpm", "yarn", "npx", "bun", "env",
                          "timeout", "gtimeout", "nohup", "xargs", "nice", "caffeinate", "time",
                          "poetry", "hatch", "tox", "nox", "rtk"})  # fmt: skip
# Runs that are idle by design (watch modes, report servers) or whose work happens in a daemon
# outside their tree (Gradle, Bazel): never judged hung.
NEVER_HUNG_PROGRAMS = frozenset({"ng", "karma", "gradle", "gradlew", "gradledaemon", "bazel",
                                 "bazelisk"})  # fmt: skip
NEVER_HUNG_ARGS = frozenset({"--watch", "--watchall", "watch", "show-report", "--ui"})
START_TOLERANCE_S = 0.05


def scan_processes() -> dict:
    """The user's own processes: ``{pid: {ppid, argv, name, cpu_s, started, sid}}``, and the
    pids launchd runs as jobs under ``"launchd_jobs"``. Other users' processes are left out:
    agentprof never stops them."""
    import psutil

    uid, out = os.getuid(), {}
    for p in psutil.process_iter(["pid", "ppid", "uids", "name", "cmdline", "cpu_times",
                                  "create_time"]):  # fmt: skip
        try:
            info = p.info
            if not info["uids"] or info["uids"].real != uid:
                continue
            cpu = info["cpu_times"]
            try:
                sid = os.getsid(info["pid"])
            except OSError:
                sid = None
            out[info["pid"]] = {
                "ppid": info["ppid"] or 0, "argv": info["cmdline"] or [], "name": info["name"],
                "cpu_s": round((cpu.user + cpu.system) if cpu else 0.0, 1),
                "started": info["create_time"] or 0.0, "sid": sid,
            }  # fmt: skip
        except (psutil.Error, OSError):
            continue
    return {"procs": out, "launchd_jobs": _launchd_jobs()}


def _launchd_jobs() -> set[int]:
    try:
        r = subprocess.run(["/bin/launchctl", "list"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return set()
    jobs = set()
    for line in r.stdout.splitlines()[1:]:
        first = line.split("\t", 1)[0].strip()
        if first.isdigit():
            jobs.add(int(first))
    return jobs


def test_runs(
    procs: dict, classifier=None, launchd_jobs: frozenset | set = frozenset()
) -> list[dict]:
    """Test runs among ``procs`` (from :func:`scan_processes`), whatever the language: each is
    the outermost process with the test-run role and everything under it.

    ``orphaned``: nobody can still be waiting for it. Its parent chain reaches launchd through
    pass-through processes only; the session it was started in has no live leader outside the
    run; and launchd does not run it (or its launcher) as a job. ``chain``: the pass-through
    ancestors that exist only for this run (each has no other child), stopped with it."""
    from agentprof import roles

    clf = classifier or roles.Classifier.default()
    tree = {pid: (p["ppid"], p["argv"], p["name"]) for pid, p in procs.items()}
    cls = clf.classify_tree(tree)
    kids: dict[int, list[int]] = {}
    for pid, p in procs.items():
        kids.setdefault(p["ppid"], []).append(pid)
    parsed: dict[int, object] = {}

    def program(pid: int) -> str | None:
        if pid not in parsed:
            p = procs[pid]
            parsed[pid] = roles.parse(p["argv"], p["name"])
        got = parsed[pid]
        return got.program if got is not None else None

    out = []
    for pid, c in cls.items():
        parent = procs[pid]["ppid"]
        if c.role != "test-run" or (parent in cls and cls[parent].role == "test-run"):
            continue
        members, todo = [], [pid]
        while todo:
            q = todo.pop()
            members.append(q)
            todo.extend(kids.get(q, []))
        chain, shared, up, below, reached = [], False, parent, pid, False
        for _ in range(12):
            if up <= 1:
                reached = up == 1
                break
            if up not in procs:  # another user's process, or gone: not ours to judge
                break
            prog = program(up)
            if cls[up].role == "agent" or prog is None:
                break
            if prog not in PASS_THROUGH and cls[up].role != "test-run":
                break
            if set(kids.get(up, [])) - {below}:
                shared = (
                    True  # it runs other work too: never stopped, and neither is anything above
                )
            if not shared:
                chain.append(up)
            below, up = up, procs[up]["ppid"]
        top = chain[-1] if chain else pid
        sid = procs[pid].get("sid")
        ours = set(members) | set(chain)
        leader_alive = sid is not None and sid in procs and sid not in ours
        orphaned = (
            reached and not leader_alive and top not in launchd_jobs and pid not in launchd_jobs
        )
        argv = [a.lower() for a in procs[pid]["argv"]]
        never = c.program in NEVER_HUNG_PROGRAMS or any(a in NEVER_HUNG_ARGS for a in argv)
        out.append({
            "pid": pid, "started": procs[pid]["started"], "program": c.program,
            "ecosystem": c.ecosystem, "members": sorted(members), "chain": chain,
            "orphaned": orphaned, "never_hung": never,
            "targets": [(m, procs[m]["started"]) for m in sorted(members) + chain],
            "cpu_s": round(sum(procs[m]["cpu_s"] for m in members), 1),
            "command": " ".join(procs[pid]["argv"][:6])[:160],
        })  # fmt: skip
    return out


def _stop(targets: list, *, grace_s: float, kill=os.kill, alive=None, sleep=time.sleep) -> dict:
    """SIGTERM each (pid, started), wait up to ``grace_s``, SIGKILL any still there. A pid is
    only signalled while its start time still matches (no harm to a reused pid)."""
    import signal

    alive = alive or _alive
    termed, killed, gone, denied = [], [], [], []
    for pid, started in targets:
        if not alive(pid, started):
            gone.append(pid)
            continue
        try:
            kill(pid, signal.SIGTERM)
            termed.append(pid)
        except ProcessLookupError:
            gone.append(pid)
        except PermissionError:
            denied.append(pid)
    waited = 0.0
    while waited < grace_s and any(alive(p, s) for p, s in targets):
        sleep(0.5)
        waited += 0.5
    for pid, started in targets:
        if alive(pid, started):
            try:
                kill(pid, signal.SIGKILL)
                killed.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
    left = [pid for pid, started in targets if alive(pid, started)]
    return {"terminated": termed, "killed": killed, "gone": gone, "denied": denied, "left": left}


def _alive(pid: int, started: float) -> bool:
    import psutil

    try:
        return abs(psutil.Process(pid).create_time() - started) < START_TOLERANCE_S
    except (psutil.Error, OSError):
        return False


def _blocked_in(history: dict, now: float, key: tuple, cooldown_min: float, cap: int) -> str | None:
    """Steward.blocked on a copy of the history, for use off the collector thread."""
    times = [t for t in history.get(key, []) if t >= now - DAY_S]
    if times and now - times[-1] < cooldown_min * 60:
        return f"cooldown ({int((cooldown_min * 60 - (now - times[-1])) / 60) + 1} min left)"
    if len(times) >= cap:
        return f"daily cap of {cap} reached"
    return None


class HungTests(Action):
    """Stop test runs whose session is gone and that stopped working (see HungTestsAction).

    A run hung this way still counts against the test guard's slots: on 2026-12-22 two
    pytest runs orphaned around 12-10 had held 2 of the 8 slots for 11 days. The whole run is
    stopped (SIGTERM, then SIGKILL after ``grace_s``), with the shells and launchers that only
    existed to start it; a check afterwards confirms they are gone. At most one run per check
    and ``max_runs_per_day`` in all. The idle clock lives in memory: after a collector restart
    a run must be idle for ``idle_minutes`` again before it is stopped."""

    name = "hung-tests"
    key = "hung_tests"
    verify_after_s = 30.0

    def __init__(self, scan: Callable[[], dict] | None = None, stop=None, classifier=None) -> None:
        super().__init__()
        self.scan = scan or scan_processes
        self.stop = stop or _stop
        self.classifier = classifier  # None: the default packs plus [roles] rules from config
        self.next_check = 0.0
        # (pid, started) -> (cpu seconds and member set when the quiet stretch began, its start)
        self.quiet_since: dict[tuple[int, float], tuple[float, tuple, float]] = {}

    def _classifier(self):
        if self.classifier is not None:
            return self.classifier
        from agentprof import config, roles

        return roles.classifier_from_config(config.load_safe()[0])

    def plan(self, sw, cfg, ctx, *, off):
        a = cfg.hung_tests
        now = sw.now()
        if a.mode == "off":
            self.status = {}
            return None
        if now < self.next_check:
            return None
        self.next_check = now + a.check_every_s
        quiet, settings, mode = dict(self.quiet_since), asdict(a), a.mode
        # Cooldowns and caps are read here, on the collector thread, from a copy of the history.
        history = {k: list(v) for k, v in sw.history.items() if k[0] == self.name}

        def job() -> JobResult:
            seen = self.scan()
            procs, jobs = seen["procs"], seen.get("launchd_jobs", set())
            runs = test_runs(procs, self._classifier(), jobs)
            t = sw.now()
            fresh, hung = {}, []
            for r in runs:
                key = (r["pid"], r["started"])
                mem = tuple(r["members"])
                cpu0, mem0, since = quiet.get(key, (r["cpu_s"], mem, t))
                if abs(r["cpu_s"] - cpu0) > 1.0 or mem != mem0:
                    cpu0, mem0, since = r["cpu_s"], mem, t  # it worked: a new quiet stretch
                fresh[key] = (cpu0, mem0, since)
                r["idle_min"] = round((t - since) / 60, 1)
                r["age_h"] = round((t - r["started"]) / 3600, 1)
                if (r["orphaned"] and not r["never_hung"] and t - since >= a.idle_minutes * 60
                        and t - r["started"] >= a.min_age_hours * 3600):  # fmt: skip
                    hung.append(r)
            info = {"quiet": fresh, "runs": len(runs), "orphaned": sum(r["orphaned"] for r in runs),
                    "hung": len(hung)}  # fmt: skip
            waiting = []
            for r in sorted(hung, key=lambda r: r["started"]):
                target = f"{r['pid']}:{r['started']:.2f}"
                if off:
                    waiting.append("off")
                    break
                if mode == "dry-run":  # one notice per run, ever
                    why = _blocked_in(history, t, (self.name, mode, target), 0, 1)
                else:
                    every = {
                        "all": sorted(x for k, v in history.items() if k[1] == mode for x in v)
                    }
                    why = (_blocked_in(every, t, "all", 0, a.max_runs_per_day)
                           or _blocked_in(history, t, (self.name, mode, target), a.cooldown_min,
                                          a.max_per_day))  # fmt: skip
                if why:
                    waiting.append(f"{r['pid']}: {why}")
                    continue
                reason = {k: r[k] for k in ("pid", "started", "program", "ecosystem", "members",
                                            "chain", "targets", "cpu_s", "idle_min", "age_h",
                                            "command")}  # fmt: skip
                label = (f"a {r['ecosystem'] + ' ' if r['ecosystem'] else ''}{r['program']} run "
                         f"(pid {r['pid']}), {r['age_h']:g} h old, idle {r['idle_min']:g} min, "
                         "its session gone")  # fmt: skip
                if mode == "dry-run":
                    return JobResult([Decision(
                        self.name, "dry-run", "would", reason, settings, target=target,
                        note=("agentprof would stop a hung test run (dry run)",
                              f"{label}. Set steward.hung_tests.mode to on to let agentprof do it."),
                    )], info)  # fmt: skip
                t0 = time.monotonic()
                result = self.stop([tuple(x) for x in r["targets"]], grace_s=a.grace_s)
                ok = not result["left"]
                # One run per check: the next one waits for the next check (and its own check).
                return JobResult([Decision(
                    self.name, "on", "done" if ok else "failed", reason, settings, result,
                    target=target, duration_ms=int((time.monotonic() - t0) * 1000),
                    note=("agentprof stopped a hung test run", f"{label}; its test slot is free.")
                    if ok else ("agentprof could not stop a hung test run",
                                f"{label}; still running: {result['left']}."),
                )], info)  # fmt: skip
            if waiting:
                info["waiting"] = "; ".join(waiting)
            return JobResult([], info)

        return job

    def on_result(self, sw, res):
        self.quiet_since = res.info.get("quiet", self.quiet_since)
        self.status = {k: v for k, v in res.info.items()
                       if k in ("runs", "orphaned", "hung", "waiting")}  # fmt: skip

    def verify_job(self, sw, cfg, ctx, v) -> Job:
        settings = asdict(cfg.hung_tests)
        before = v["before"]

        def job() -> JobResult:
            procs = self.scan()["procs"]
            left = sorted(pid for pid, started in before.get("targets", [])
                          if pid in procs and abs(procs[pid]["started"] - started) < START_TOLERANCE_S)  # fmt: skip
            return JobResult([Decision(
                self.name, "on", "not-verified" if left else "verified", before, settings,
                {"still_running": left}, target=v["target"], run_id=v["run_id"],
                note=("a hung test run did not stop", f"Still running: {left}.") if left else None,
            )])  # fmt: skip

        return job


# ---------------------------------------------------------------------------- docker box link
class DockerBox(Action):
    """Probe a remote Docker context; after ``failures`` failed probes in a row (reset by any
    sampling gap, so sleep does not count), restart its forwarder's LaunchAgent, once no test
    run or docker command is using it; a minute later check it answers. A missing docker CLI
    or unknown context is "cannot check", never a failure. Without ``launch_agent`` it only
    reports. Counts the SSH master's open docker.sock channels when ``master_pattern`` is set."""

    name = "docker-box"
    key = "docker_box"
    verify_after_s = 60.0
    probe_timeout_s = 15.0

    def __init__(self) -> None:
        super().__init__()
        self.next_check = 0.0
        self.failed = 0

    @staticmethod
    def context_of(cfg: StewardConfig) -> str:
        return cfg.docker_box.context or cfg.docker_context.context

    def plan(self, sw, cfg, ctx, *, off):
        a = cfg.docker_box
        now = sw.now()
        if a.mode == "off":
            self.status = {}
            return None
        if ctx.gap:
            self.failed = 0  # failures before a sleep or a stall say nothing about now
        if now < self.next_check:
            return None
        self.next_check = now + a.check_every_s
        context = self.context_of(cfg)
        blocked = None if off else sw.blocked(self.name, a.mode, a.cooldown_min, a.max_per_day,
                                              context)  # fmt: skip
        settings, failed_before = asdict(a), self.failed
        may_act = not off and blocked is None and bool(a.launch_agent)
        why_not = "off" if off else (blocked or "no launch_agent set (report only)")

        def job() -> JobResult:
            state, channels = (
                _probe(sw, context, self.probe_timeout_s),
                _channels(sw, a.master_pattern),
            )
            if state == "unknown":
                return JobResult(info={"answers": None, "failed": failed_before, "channels": channels,
                                       "waiting": f"cannot check {context} (docker CLI or context missing)"})  # fmt: skip
            failed = 0 if state == "ok" else failed_before + 1
            info = {"answers": state == "ok", "failed": failed, "channels": channels}
            if failed < a.failures:
                return JobResult(info=info)
            if not may_act:
                return JobResult(info={**info, "waiting": why_not})
            busy = _busy_count(sw)
            if busy:
                return JobResult(info={**info, "waiting": busy})
            reason = {"failed_probes": failed, "channels": channels}
            if a.mode == "dry-run":
                return JobResult([Decision(
                    self.name, "dry-run", "would", reason, settings, target=context,
                    note=(f"agentprof would restart the {context} forwarder (dry run)",
                          f"{context} failed {failed} probes in a row. Set "
                          "steward.docker_box.mode to on to let agentprof do it."),
                )], {**info, "failed": 0})  # fmt: skip
            label = f"gui/{os.getuid()}/{a.launch_agent}"
            ok, detail, ms = _timed(lambda: sw.run(["/bin/launchctl", "kickstart", "-k", label],
                                                   timeout=20))  # fmt: skip
            return JobResult([Decision(
                self.name, "on", "done" if ok else "failed", reason, settings, detail,
                target=context, duration_ms=ms,
                note=(f"agentprof restarted the {context} forwarder",
                      f"{context} failed {failed} probes in a row.") if ok else
                     (f"agentprof could not restart {a.launch_agent}",
                      f"Run `launchctl kickstart -k {label}`."),
            )], {**info, "failed": 0})  # fmt: skip

        return job

    def on_result(self, sw, res):
        self.failed = res.info.get("failed", self.failed)
        self.status = {k: v for k, v in res.info.items()
                       if k in ("answers", "failed", "channels", "waiting")}  # fmt: skip

    def verify_job(self, sw, cfg, ctx, v) -> Job:
        settings, context = asdict(cfg.docker_box), v.get("target") or self.context_of(cfg)
        launch_agent = cfg.docker_box.launch_agent

        def job() -> JobResult:
            ok = _probe(sw, context, self.probe_timeout_s) == "ok"
            return JobResult([Decision(
                self.name, "on", "verified" if ok else "not-verified", v["before"], settings,
                {"answers": ok}, target=context, run_id=v["run_id"],
                note=None if ok else (
                    f"the {context} link is still down",
                    f"agentprof restarted {launch_agent} a minute ago and {context} still does "
                    "not answer. Check the box is awake and the forwarder log."),
            )], {"answers": ok, "failed": 0 if ok else 1})  # fmt: skip

        return job


def _probe(sw: Steward, context: str, timeout: float) -> str:
    """ "ok", "down", or "unknown" (no docker CLI, or no such context: nothing to judge)."""
    docker = procenv.which("docker")
    if docker is None:
        return "unknown"
    try:
        r = sw.run([docker, "--context", context, "info", "--format", "{{.ServerVersion}}"],
                   timeout=timeout)  # fmt: skip
    except subprocess.TimeoutExpired:
        return "down"  # a frozen link hangs: that is the failure this watches for
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if r.returncode == 0:
        return "ok"
    err = (r.stderr or "").lower()
    if "context" in err and ("not found" in err or "does not exist" in err):
        return "unknown"
    return "down"


def _channels(sw: Steward, pattern: str) -> int | None:
    """Open docker.sock channels held by the oldest process matching ``pattern`` (the
    forwarder's long-lived SSH master); None when no pattern or no such process."""
    if not pattern:
        return None
    try:
        r = sw.run(["/usr/bin/pgrep", "-o", "-f", pattern], timeout=5)
        pids = [p for p in r.stdout.split() if p.isdigit()]
        if not pids:
            return None
        r = sw.run(["/usr/sbin/lsof", "-p", pids[0]], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return sum(1 for line in (r.stdout or "").splitlines() if "docker.sock" in line)
