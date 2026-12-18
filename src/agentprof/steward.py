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
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agentprof import clock, paths, procenv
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

    def __init__(self) -> None:
        self.status: dict = {}

    def settings(self, cfg: StewardConfig):
        return getattr(cfg, self.key)

    def plan(self, sw: Steward, cfg: StewardConfig, ctx: StepContext, *, off: bool) -> Job | None:
        raise NotImplementedError

    def on_result(self, sw: Steward, res: JobResult) -> None:
        pass

    def on_error(self, sw: Steward) -> None:
        pass

    def restore(self, sw: Steward, rows: list[dict]) -> None:
        pass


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

    def __init__(self) -> None:
        super().__init__()
        self.verify: dict | None = None  # a done restart waiting for its check

    def plan(self, sw, cfg, ctx, *, off):
        a = cfg.fseventsd
        fs = ctx.daemons.get("fseventsd") or {}
        fresh = ctx.daemons_age_s is not None and ctx.daemons_age_s <= self.max_reading_age_s
        gb = float(fs.get("gb") or 0) if fs.get("seen") else 0.0
        minutes = sw.pressure_minutes()
        self.status = {"gb": gb, "pressure_minutes": round(minutes, 1)}
        v = self.verify
        if v is not None:
            if sw.now() - v["at"] >= VERIFY_AFTER_S:
                self.verify = None
                return self._verify_job(sw, cfg, ctx, v)  # even when off: it only reads
            return None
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

    def on_result(self, sw, res):
        for d in res.decisions:
            if d.outcome == "done":
                self.verify = {"at": sw.now(), "run_id": d.run_id, "old_pid": d.reason.get("pid"),
                               "before": d.reason}  # fmt: skip

    def restore(self, sw, rows):
        """A restart done shortly before a collector restart still gets its check."""
        checked = {r["run_id"] for r in rows if r["outcome"] in ("verified", "not-verified")}
        for r in sorted(rows, key=lambda r: r["epoch"]):
            if (r["name"] == self.name and r["outcome"] == "done" and r["run_id"] not in checked
                    and sw.now() - r["epoch"] < 600):  # fmt: skip
                self.verify = {"at": r["epoch"], "run_id": r["run_id"],
                               "old_pid": r["reason"].get("pid"), "before": r["reason"]}  # fmt: skip

    def _verify_job(self, sw, cfg, ctx, v) -> Job:
        settings = asdict(cfg.fseventsd)
        level, compressor = ctx.pressure_level, ctx.compressor_bytes

        def job() -> JobResult:
            pid = _pid_of(sw, "fseventsd")
            fresh = pid is not None and pid != v.get("old_pid")
            result = {
                "new_pid": pid,
                "old_pid": v.get("old_pid"),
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

    def config_file(self) -> Path:
        if self._config_override is not None:
            return self._config_override
        base = os.environ.get("DOCKER_CONFIG")
        return (
            Path(base).expanduser() / "config.json"
            if base
            else Path.home() / ".docker" / "config.json"
        )

    def current(self) -> str:
        """The docker CLI's context as `docker context show` reports it (env aside)."""
        try:
            data = json.loads(self.config_file().read_text())
        except (OSError, ValueError):
            return "default"
        ctx = data.get("currentContext") if isinstance(data, dict) else None
        return ctx if isinstance(ctx, str) and ctx else "default"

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
