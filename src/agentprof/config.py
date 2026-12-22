"""Configuration (spec §E.2): dataclass defaults <- config.toml <- environment overrides.

Environment overrides: ``AGENTPROF_HOME``, ``AGENTPROF_CONFIG``, and
``AGENTPROF_INTERVAL_HOST`` / ``AGENTPROF_INTERVAL_PROC`` / ``AGENTPROF_INTERVAL_DOCKER``
(seconds). There are no secrets, tokens or credentials in this tool by design.
"""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from agentprof import paths
from agentprof.jobs.outcome import merged_rules


@dataclass
class InterestingConfig:
    min_cpu_percent: float = 1.0
    min_rss_mb: float = 200.0


@dataclass
class CollectConfig:
    host_interval_s: float = 5.0
    proc_interval_s: float = 5.0
    uss_every_n: int = 3
    idle_every_n: int = 12
    docker_interval_s: float = 15.0
    docker_max_backoff_s: float = 300.0
    docker_enabled: bool = True
    # Other users' processes (root/system daemons) via setuid /bin/ps; /usr/bin/top for their
    # footprint only when one is resident above system_escalate_gb (top costs ~1.7 s CPU).
    system_interval_s: float = 15.0
    system_escalate_gb: float = 1.0
    # Time limit for one process walk; past it the walk stops and the cycle keeps what it has,
    # so the host sample is still written while the machine is swapping hard. 0 = no limit.
    proc_budget_s: float = 10.0
    interesting: InterestingConfig = field(default_factory=InterestingConfig)


@dataclass
class PrivacyConfig:
    argv_level: str = "category"
    store_cmdline: bool = False
    redact_patterns: list[str] = field(default_factory=list)


@dataclass
class StorageConfig:
    retention_days_samples: int = 14
    retention_days_jobs: int = 90
    retention_days_log: int = 30
    max_db_mb: int = 2000
    spool_keep_days: int = 7
    prune_every_h: float = 6.0


@dataclass
class ReportConfig:
    daily_hour_local: int = 7


@dataclass
class LimiterConfig:
    """The pytest limit. ``max_runs`` and ``max_workers`` are the limits pytest-guard enforces:
    agentprof writes them to guards.env (see GuardsConfig), so changing them here changes the
    guard. Reports and analysis use the same values."""

    max_runs: int = 8  # concurrent pytest invocations (parent processes)
    max_workers: int = 2  # xdist workers per invocation
    mode: str = "rejecting"  # "rejecting" (deny + agent retry) | "queueing"
    source: str = "~/.claude/hooks/pytest-guard.sh"  # the guard that enforces it (report text)
    # A rejection is attributed to the next job requested by the same session and category
    # within this window; the gap is that job's rejection back-off.
    backoff_window_min: float = 15.0

    def describe(self) -> str:
        return f"{self.max_runs} concurrent runs × {self.max_workers} xdist workers"


@dataclass
class GuardsConfig:
    """Limits for the guards outside agentprof (pytest-guard, build-guard, memcap, grep-guard).

    They do not read TOML: agentprof writes these values, with ``limiter.max_runs`` and
    ``limiter.max_workers``, to ``guards.env`` (plain ``KEY=value`` lines) whenever the settings
    change, and the guards read that file. An environment variable of the same name still wins
    for one command. Invalid values fall back to the defaults.
    """

    pytest_max_load_per_cpu: int = 3  # pytest-guard: refuse at 1-minute load >= this x CPUs
    pytest_total_max_gb: int = 16  # pytest-guard: refuse when all pytest runs hold this much
    build_max_dotnet: int = 3  # build-guard: concurrent dotnet build/test/publish
    build_max_node: int = 4  # build-guard: concurrent heavy node tools (tsc, ng test, ...)
    build_max_load_per_cpu: int = 3  # build-guard: refuse at load >= this x CPUs
    memcap_cap_gb: float = 16.0  # memcap: stop a test run past this footprint
    memcap_pressure_cap_gb: float = 8.0  # memcap: ... or past this under memory pressure
    memcap_min_kill_gb: float = 4.0  # `memcap kill` refuses below this footprint
    grep_max_mb: int = 2048  # grep-guard: stop a grep past this much memory


# guards.env name -> (section, key). The guards read these names.
GUARD_ENV: dict[str, tuple[str, str]] = {
    "PYTEST_MAX_RUNS": ("limiter", "max_runs"),
    "PYTEST_MAX_WORKERS": ("limiter", "max_workers"),
    "PYTEST_MAX_LOAD_PER_CPU": ("guards", "pytest_max_load_per_cpu"),
    "PYTEST_TOTAL_MAX_GB": ("guards", "pytest_total_max_gb"),
    "BUILD_MAX_DOTNET": ("guards", "build_max_dotnet"),
    "BUILD_MAX_NODE": ("guards", "build_max_node"),
    "BUILD_MAX_LOAD_PER_CPU": ("guards", "build_max_load_per_cpu"),
    "MEMCAP_CAP_GB": ("guards", "memcap_cap_gb"),
    "MEMCAP_PRESSURE_CAP_GB": ("guards", "memcap_pressure_cap_gb"),
    "MEMCAP_MIN_KILL_GB": ("guards", "memcap_min_kill_gb"),
    "GREP_GUARD_MAX_MB": ("guards", "grep_max_mb"),
}


@dataclass
class RunawayConfig:
    """Thresholds for runaway-process detection and pressure-incident grouping.

    A *group* is a root process plus its same-family descendants (e.g. a pytest run and its
    xdist workers); its size is the sum of their ``phys_footprint``.
    """

    track_min_gb: float = 1.0  # groups below this are not tracked at all
    spike_gb: float = 16.0  # flagged as soon as a group reaches this size
    spike_window_min: float = 10.0  # from spike_gb/2 to spike_gb within this long -> "spike"
    spike_rate_gb_per_min: float = 1.5  # ... or grew at least this fast on average -> "spike"
    # Big and climbing fast, but short-lived: a grep grew ~0.8 GB/min to 13 GB and ended at 16
    # minutes, below spike_gb and before leak_age_min (2026-11-09). At least fast_gb, reached at
    # an average of at least fast_rate_gb_per_min since first tracked -> "spike".
    fast_gb: float = 8.0
    fast_rate_gb_per_min: float = 0.75
    leak_min_gb: float = 4.0  # 'leak': at least this big ...
    leak_age_min: float = 20.0  # ... running at least this long ...
    leak_growth_gb: float = 2.0  # ... and grown this much since first tracked
    incident_merge_gap_s: float = 120.0  # warning stretches closer than this are one incident
    # Incidents also start when host CPU averages >= incident_cpu_percent over
    # incident_cpu_window_s (macOS can report "normal" pressure while the machine is pinned).
    incident_cpu_percent: float = 90.0
    incident_cpu_window_s: float = 180.0


@dataclass
class WatchConfig:
    """Early-warning lines for named system daemons (see ``sampler/daemonwatch.py``).

    ``daemons`` maps a process name to its warning size in GB; setting it in config.toml
    replaces the whole map. Crossing the line logs a warning, shows in ``agentprof status`` and,
    with ``notify``, posts a macOS notification; another notice follows for every further
    ``renotify_step_gb`` of growth, and the warning clears below ``clear_ratio`` of the line.
    Only other users' processes (root daemons) above ``collect.interesting.min_rss_mb`` are
    seen, so a line below that floor never fires. Invalid values fall back to the defaults.
    """

    daemons: dict[str, float] = field(default_factory=lambda: {"fseventsd": 3.0})
    renotify_step_gb: float = 2.0
    clear_ratio: float = 0.8
    notify: bool = True


@dataclass
class PileupConfig:
    """Early warning for many copies of one program (see ``sampler/pileup.py``).

    A name's baseline is the lowest of its per-minute peak counts over ``window_min``. A pile-up
    is at least ``growth`` more than that, at least ``growth`` copies older than ``min_age_s``,
    the extra copies averaging ``min_copy_mb`` and together ``min_total_gb``. Another notice
    follows each time the count grows by ``renotify_factor``. Invalid values fall back to the
    defaults.
    """

    enabled: bool = True
    growth: int = 30
    min_age_s: float = 180.0  # at least `growth` copies this old: stuck ones do not end
    min_copy_mb: float = 100.0  # extra copies must average this much (not shells or helpers)
    min_total_gb: float = 2.0
    window_min: float = 30.0
    renotify_factor: float = 1.5
    notify: bool = True


@dataclass
class DiskConfig:
    """Free-space lines for the data volume (see ``sampler/diskwatch.py`` and ``cleanup.py``).

    Below ``warn_gb`` free the collector logs a warning and notifies. Below ``clean_gb`` it also
    starts ``agentprof cleanup --auto`` in the background (when ``auto_clean``): caches that
    rebuild themselves, each skipped while its tool is busy. Below ``urgent_gb`` that run also
    lists removable git worktrees under ``worktree_roots`` and asks (by notification) before
    any are removed; worktrees are never removed automatically. A level clears once free space
    is ``clear_margin_gb`` above its line. Automatic runs are at least ``cooldown_h`` apart,
    except that reaching a worse level starts one at once. Invalid values fall back to the
    defaults.
    """

    enabled: bool = True
    path: str = "~"  # any path on the volume to watch
    interval_s: float = 60.0
    warn_gb: float = 100.0
    clean_gb: float = 50.0
    urgent_gb: float = 20.0
    clear_margin_gb: float = 5.0
    auto_clean: bool = True
    cooldown_h: float = 6.0
    notify: bool = True
    worktree_roots: list[str] = field(default_factory=list)
    worktree_min_age_days: float = 7.0
    # Folders whose *.json files carry a "cwd" key for a live agent session (Claude Code's
    # session files); a worktree a session was started in counts as in use.
    session_dirs: list[str] = field(default_factory=lambda: ["~/.claude/sessions"])


MODES = ("off", "dry-run", "on")


@dataclass
class FseventsdAction:
    """Restart fseventsd when it has grown past ``over_gb`` and memory pressure has been at
    warning or worse for ``pressure_minutes``. Needs the sudoers rule for exactly
    ``/usr/bin/killall fseventsd``; without it the action fails and notifies instead."""

    mode: str = "dry-run"  # off | dry-run (log and notify only) | on
    over_gb: float = 3.0
    pressure_minutes: float = 10.0
    cooldown_min: float = 120.0
    max_per_day: int = 3


@dataclass
class DockerContextAction:
    """Switch the docker CLI back to ``context`` when something (usually a Docker Desktop
    launch) changed it, once ``context`` answers and no test run is active."""

    mode: str = "dry-run"  # off | dry-run | on
    context: str = "dockerbox"
    check_every_s: float = 60.0
    cooldown_min: float = 15.0
    max_per_day: int = 10


@dataclass
class CompilerServersAction:
    """Shut down idle C# compiler servers (VBCSCompiler) and MSBuild worker nodes: at least
    ``min_gb`` each, no CPU used for ``idle_minutes``, no build or test running anywhere, and
    (with ``only_under_pressure``) memory pressure at warning or worse. They start again on
    the next build. Uses `dotnet build-server shutdown --vbcscompiler --msbuild`."""

    mode: str = "dry-run"  # off | dry-run | on
    min_gb: float = 4.0
    idle_minutes: float = 10.0
    only_under_pressure: bool = True
    check_every_s: float = 60.0
    cooldown_min: float = 30.0
    max_per_day: int = 12


@dataclass
class HungTestsAction:
    """Stop hung test runs, in any language: the session that started the run is gone (its
    parent chain reaches launchd through shells and launchers only), the whole run has used
    no CPU for ``idle_minutes``, and it started at least ``min_age_hours`` ago. Such a run
    still holds a test-guard slot. SIGTERM, then SIGKILL after ``grace_s``."""

    mode: str = "dry-run"  # off | dry-run | on
    idle_minutes: float = 30.0
    min_age_hours: float = 2.0
    grace_s: float = 5.0
    check_every_s: float = 120.0
    cooldown_min: float = 5.0  # per run
    max_per_day: int = 3  # per run
    max_runs_per_day: int = 5  # all runs together


@dataclass
class DockerBoxAction:
    """Keep the remote Docker box link up: probe ``context`` every ``check_every_s``; after
    ``failures`` failed probes in a row, restart the forwarder's LaunchAgent (`launchctl
    kickstart -k`). Also reports the SSH master's open docker.sock channels (the link froze
    at ~250 on 2026-12-14); a finding at ``warn_channels``."""

    mode: str = "off"  # off | dry-run | on (off by default: it needs a remote context)
    context: str = ""  # "" = steward.docker_context.context
    launch_agent: str = ""  # the forwarder's LaunchAgent label; "" = report only
    master_pattern: str = ""  # pgrep -f pattern for its SSH master; "" = no channel count
    check_every_s: float = 60.0
    failures: int = 3
    warn_channels: int = 150
    cooldown_min: float = 15.0
    max_per_day: int = 10


@dataclass
class SpotlightCheck:
    """Check that Spotlight leaves these folders alone. Report only: excluding a folder needs
    System Settings > Spotlight > Search Privacy (macOS ignores .metadata_never_index). The
    first check runs 10 minutes after the collector starts."""

    mode: str = "on"  # off | on
    exclude: list[str] = field(default_factory=list)  # e.g. ["~/code/bigrepo"]
    check_every_h: float = 6.0


@dataclass
class StewardConfig:
    """Actions agentprof takes on its own (see steward.py). ``agentprof steward off`` stops
    them all at once, even when config.toml is broken. Each action has a mode, a cooldown
    and a daily cap; every decision is recorded (``agentprof actions``)."""

    notify: bool = True
    fseventsd: FseventsdAction = field(default_factory=FseventsdAction)
    docker_context: DockerContextAction = field(default_factory=DockerContextAction)
    spotlight: SpotlightCheck = field(default_factory=SpotlightCheck)
    compiler_servers: CompilerServersAction = field(default_factory=CompilerServersAction)
    docker_box: DockerBoxAction = field(default_factory=DockerBoxAction)
    hung_tests: HungTestsAction = field(default_factory=HungTestsAction)


@dataclass
class HealthConfig:
    """Lines for `agentprof watch` and the collector's health banners (watchreport.py). A
    finding raises one banner when it appears (``banners``) and is listed in `status` until it
    clears. Invalid values fall back to the defaults."""

    banners: bool = True
    stale_sample_s: float = 120.0  # newest host sample older than this: the collector is stuck
    load_per_cpu: float = 2.0  # 5-minute load at or above this many per CPU
    swap_gb: float = 16.0  # swap in use at or above this
    compressed_gb: float = 24.0  # memory held by the compressor at or above this
    pressure_minutes: float = 15.0  # memory pressure at warning or worse this long
    # Above ordinary peaks: C# compiles reach 8-8.7 GB and a full Datum.Tests run ~11 GB
    # (2026-12-18); real runaways were 36 GB (fseventsd) and 114 GB (a looping test).
    runaway_gb: float = 12.0  # a runaway group at or above this size
    refusals_per_30min: int = 10  # one session refused this often per 30 minutes
    memcap_log: str = "~/Library/Logs/memcap.log"


@dataclass
class RolesConfig:
    """Extra rules for the process-role classifier (roles.py), tried before the built-in packs.
    Each is a table: ``role`` (one of roles.ROLES), ``programs`` (program names) or ``paths``
    (substrings of the program's path), and optionally ``subs`` (the subcommand), ``arg1`` (the
    word after it), ``words`` (any positional word), ``args`` (words that must all appear),
    ``ecosystem`` (one of roles.ECOSYSTEMS) and ``id``; ``x*`` matches a prefix and ``*x`` a
    suffix. Invalid rules are ignored; `agentprof settings check` lists them."""

    rules: list[dict] = field(default_factory=list)


@dataclass
class OffloadConfig:
    """Weights for the offload-candidate score (spec §G.3)."""

    w_frequency: float = 0.15
    w_queue_delay: float = 0.20
    w_resource: float = 0.20
    w_setup_overhead: float = 0.10
    w_dependency: float = 0.15
    w_os_arch: float = 0.10
    w_local_coupling: float = 0.10
    # Per-category hints, e.g. {"pytest": {"dependency_complexity": 0.6}}. Unknown -> 0.5,
    # flagged "unresolved" in the report.
    category_hints: dict[str, dict[str, float]] = field(default_factory=dict)


@dataclass
class DiscoveryConfig:
    dev_roots: list[str] = field(
        default_factory=lambda: ["~/dev", "~/_code", "~/code", "~/src", "~/Projects"]
    )
    max_repos: int = 200


@dataclass
class Config:
    collect: CollectConfig = field(default_factory=CollectConfig)
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    report: ReportConfig = field(default_factory=ReportConfig)
    limiter: LimiterConfig = field(default_factory=LimiterConfig)
    guards: GuardsConfig = field(default_factory=GuardsConfig)
    runaway: RunawayConfig = field(default_factory=RunawayConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    pileup: PileupConfig = field(default_factory=PileupConfig)
    disk: DiskConfig = field(default_factory=DiskConfig)
    steward: StewardConfig = field(default_factory=StewardConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    roles: RolesConfig = field(default_factory=RolesConfig)
    offload: OffloadConfig = field(default_factory=OffloadConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    outcome: dict = field(default_factory=lambda: merged_rules(None))
    categories_extra: dict[str, str] = field(default_factory=dict)
    source: str | None = None  # path the config was loaded from, if any

    # Convenience paths -------------------------------------------------------------
    @property
    def home(self) -> Path:
        return paths.home()

    @property
    def db_path(self) -> Path:
        return paths.db_path()

    @property
    def spool_dir(self) -> Path:
        return paths.spool_dir()

    @property
    def reports_dir(self) -> Path:
        return paths.reports_dir()

    @property
    def logs_dir(self) -> Path:
        return paths.logs_dir()

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("source", None)
        return d


def _apply(obj, data: dict) -> None:
    """Overlay TOML table ``data`` onto dataclass ``obj``; unknown keys are ignored."""
    by_name = {f.name: f for f in fields(obj)}
    for key, value in data.items():
        if key not in by_name:
            continue
        current = getattr(obj, key)
        if hasattr(current, "__dataclass_fields__"):
            if isinstance(value, dict):
                _apply(current, value)
            # a scalar where a table belongs is ignored: the section keeps its defaults
        elif (
            isinstance(current, (int, float))
            and not isinstance(current, bool)
            and isinstance(value, bool)
        ):
            continue  # true/false where a number belongs: keep the default (fail closed)
        elif isinstance(current, bool):
            setattr(obj, key, bool(value))
        elif isinstance(current, float) and isinstance(value, (int, float)):
            setattr(obj, key, float(value))
        elif isinstance(current, int) and isinstance(value, int):
            setattr(obj, key, int(value))
        else:
            setattr(obj, key, value)


# The TOML tables that map onto Config sections (``outcome`` and ``categories`` are special).
SECTIONS = (
    "collect",
    "privacy",
    "storage",
    "report",
    "limiter",
    "guards",
    "runaway",
    "watch",
    "pileup",
    "disk",
    "steward",
    "health",
    "roles",
    "offload",
    "discovery",
)


# Environment overrides for sampling intervals (seconds): name -> [collect] key.
ENV_INTERVALS = (
    ("AGENTPROF_INTERVAL_HOST", "host_interval_s"),
    ("AGENTPROF_INTERVAL_PROC", "proc_interval_s"),
    ("AGENTPROF_INTERVAL_DOCKER", "docker_interval_s"),
)


def load(path: Path | None = None, *, apply_env: bool = True) -> Config:
    """Defaults <- config.toml <- environment. Raises tomllib.TOMLDecodeError (a ValueError)
    when the file does not parse; :func:`load_safe` turns that into defaults plus an error."""
    path = path or paths.config_path()
    data = None
    if path.exists():
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    return from_data(data, str(path) if data is not None else None, apply_env=apply_env)


def load_safe(path: Path | None = None) -> tuple[Config, str | None]:
    """Like :func:`load`, but a file that cannot be read or parsed gives the defaults and an
    error message instead of an exception (the collector must still start)."""
    path = path or paths.config_path()
    try:
        return load(path), None
    except (OSError, ValueError) as exc:
        return from_data(None, None), f"{path}: {exc}"


def from_data(data: dict | None, source: str | None, *, apply_env: bool = True) -> Config:
    """A Config from parsed TOML (None: defaults only). ``apply_env`` False leaves out the
    AGENTPROF_INTERVAL_* overrides, to compare the file with what it produces."""
    cfg = Config()
    if data is not None:
        cfg.source = source
        for section in SECTIONS:
            if isinstance(data.get(section), dict):
                _apply(getattr(cfg, section), data[section])
        outcome = data.get("outcome")
        cfg.outcome = merged_rules(outcome if isinstance(outcome, dict) else None)
        cats = data.get("categories")
        extra = cats.get("extra") if isinstance(cats, dict) else None
        cfg.categories_extra = dict(extra) if isinstance(extra, dict) else {}
    for env_name, attr in ENV_INTERVALS if apply_env else ():
        raw = os.environ.get(env_name)
        if raw:
            try:
                setattr(cfg.collect, attr, max(0.2, float(raw)))
            except ValueError:
                pass
    _validate_watch(cfg.watch)
    _validate_pileup(cfg.pileup)
    _validate_disk(cfg.disk)
    _validate_limits(cfg.limiter, cfg.guards)
    _validate_steward(cfg.steward)
    _validate_health(cfg.health)
    if not isinstance(cfg.roles.rules, list):
        cfg.roles.rules = []
    cfg.roles.rules = [r for r in cfg.roles.rules if isinstance(r, dict)]
    if cfg.privacy.argv_level not in ("category", "normalized", "none"):
        cfg.privacy.argv_level = "category"  # fail closed
    return cfg


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _validate_watch(w: WatchConfig) -> None:
    """Fail closed to defaults: a typo in [watch] must not stop the collector starting."""
    default = WatchConfig()
    if isinstance(w.daemons, dict):
        w.daemons = {
            str(k): float(v)
            for k, v in w.daemons.items()
            if isinstance(k, str) and _is_num(v) and v > 0
        }
    else:
        w.daemons = default.daemons
    if not _is_num(w.renotify_step_gb) or w.renotify_step_gb < 0.25:
        w.renotify_step_gb = default.renotify_step_gb
    if not _is_num(w.clear_ratio) or not 0 < w.clear_ratio < 1:
        w.clear_ratio = default.clear_ratio
    if not isinstance(w.notify, bool):
        w.notify = default.notify


def _validate_pileup(p: PileupConfig) -> None:
    """Fail closed to defaults: a typo in [pileup] must not stop the collector starting."""
    default = PileupConfig()
    for name in ("enabled", "notify"):
        if not isinstance(getattr(p, name), bool):
            setattr(p, name, getattr(default, name))
    if _is_num(p.growth) and p.growth >= 5 and float(p.growth).is_integer():
        p.growth = int(p.growth)
    else:
        p.growth = default.growth
    if not _is_num(p.min_age_s) or p.min_age_s < 0:
        p.min_age_s = default.min_age_s
    if not _is_num(p.min_copy_mb) or p.min_copy_mb < 0:
        p.min_copy_mb = default.min_copy_mb
    if not _is_num(p.min_total_gb) or p.min_total_gb < 0:
        p.min_total_gb = default.min_total_gb
    if not _is_num(p.window_min) or not 2 <= p.window_min <= 24 * 60:
        p.window_min = default.window_min
    if not _is_num(p.renotify_factor) or p.renotify_factor <= 1:
        p.renotify_factor = default.renotify_factor


def _validate_disk(d: DiskConfig) -> None:
    """Fail closed to defaults, and keep the three lines in order (warn > clean > urgent)."""
    default = DiskConfig()
    for name in ("enabled", "auto_clean", "notify"):
        if not isinstance(getattr(d, name), bool):
            setattr(d, name, getattr(default, name))
    if not isinstance(d.path, str) or not d.path:
        d.path = default.path
    for name, low in (("interval_s", 5.0), ("cooldown_h", 0.25), ("worktree_min_age_days", 1.0)):
        v = getattr(d, name)
        if not _is_num(v) or v < low:
            setattr(d, name, getattr(default, name))
    if not _is_num(d.clear_margin_gb) or d.clear_margin_gb < 0:
        d.clear_margin_gb = default.clear_margin_gb
    lines = (d.warn_gb, d.clean_gb, d.urgent_gb)
    if not all(_is_num(v) and v > 0 for v in lines) or not d.warn_gb > d.clean_gb > d.urgent_gb:
        d.warn_gb, d.clean_gb, d.urgent_gb = default.warn_gb, default.clean_gb, default.urgent_gb
    if not isinstance(d.worktree_roots, list):
        d.worktree_roots = []
    d.worktree_roots = [r for r in d.worktree_roots if isinstance(r, str) and r]
    if not isinstance(d.session_dirs, list):
        d.session_dirs = default.session_dirs
    d.session_dirs = [r for r in d.session_dirs if isinstance(r, str) and r]


GUARD_LIMIT_MAX = 1_000_000  # far above any real limit; keeps bash arithmetic in range


def _validate_limits(lim: LimiterConfig, g: GuardsConfig) -> None:
    """Fail closed to defaults. The shell guards do integer arithmetic, so their limits must be
    whole positive numbers; memcap's may be fractional. All must be finite and below
    GUARD_LIMIT_MAX."""
    dl, dg = LimiterConfig(), GuardsConfig()
    for obj, default, name in (
        (lim, dl, "max_runs"),
        (lim, dl, "max_workers"),
        *((g, dg, f.name) for f in fields(g)),
    ):
        v = getattr(obj, name)
        want_int = isinstance(getattr(default, name), int)
        if (
            not _is_num(v)
            or not math.isfinite(v)
            or not 0 < v < GUARD_LIMIT_MAX
            or (want_int and not float(v).is_integer())
        ):
            setattr(obj, name, getattr(default, name))
        elif want_int:
            setattr(obj, name, int(v))
    if g.memcap_pressure_cap_gb > g.memcap_cap_gb:
        g.memcap_cap_gb, g.memcap_pressure_cap_gb = dg.memcap_cap_gb, dg.memcap_pressure_cap_gb


def _validate_health(h: HealthConfig) -> None:
    d = HealthConfig()
    if not isinstance(h.banners, bool):
        h.banners = d.banners
    for f in fields(h):
        v, dv = getattr(h, f.name), getattr(d, f.name)
        if isinstance(dv, (int, float)) and not isinstance(dv, bool):
            if not _is_num(v) or not math.isfinite(v) or not 0 < v < GUARD_LIMIT_MAX:
                setattr(h, f.name, dv)
            elif isinstance(dv, int):
                setattr(h, f.name, int(v) if float(v).is_integer() else dv)
    if not isinstance(h.memcap_log, str) or not h.memcap_log:
        h.memcap_log = d.memcap_log


def _validate_steward(st: StewardConfig) -> None:
    """Fail closed: an unknown mode means off, never on; bad numbers fall back to defaults."""
    if not isinstance(st.notify, bool):
        st.notify = True
    for action, default in (
        (st.fseventsd, FseventsdAction()),
        (st.docker_context, DockerContextAction()),
        (st.spotlight, SpotlightCheck()),
        (st.compiler_servers, CompilerServersAction()),
        (st.docker_box, DockerBoxAction()),
        (st.hung_tests, HungTestsAction()),
    ):
        allowed = ("off", "on") if isinstance(action, SpotlightCheck) else MODES
        if action.mode not in allowed:
            action.mode = "off"
        for f in fields(action):
            v, d = getattr(action, f.name), getattr(default, f.name)
            if isinstance(d, (int, float)) and not isinstance(d, bool):
                if not _is_num(v) or not math.isfinite(v) or not 0 < v < GUARD_LIMIT_MAX:
                    setattr(action, f.name, d)
                elif isinstance(d, int):
                    setattr(action, f.name, int(v) if float(v).is_integer() else d)
    dc = st.docker_context
    if (
        not isinstance(dc.context, str)
        or not dc.context
        or not all(c.isalnum() or c in "-_." for c in dc.context)
    ):
        dc.context = DockerContextAction().context
    if not isinstance(st.compiler_servers.only_under_pressure, bool):
        st.compiler_servers.only_under_pressure = True
    db, ddb = st.docker_box, DockerBoxAction()
    for name in ("context", "launch_agent"):
        v = getattr(db, name)
        if not isinstance(v, str) or not all(c.isalnum() or c in "-_." for c in v):
            setattr(db, name, getattr(ddb, name))
    if not isinstance(db.master_pattern, str):
        db.master_pattern = ddb.master_pattern
    if not isinstance(st.spotlight.exclude, list):
        st.spotlight.exclude = SpotlightCheck().exclude
    st.spotlight.exclude = [p for p in st.spotlight.exclude if isinstance(p, str) and p]


DEFAULT_TOML = """\
# agentprof configuration. Every key is optional; defaults shown.

[collect]
host_interval_s = 5          # starting hypothesis; tune from `agentprof doctor --overhead`
proc_interval_s = 5
uss_every_n = 3              # USS every 3rd proc cycle (cost control)
idle_every_n = 12            # idle-but-large processes stored every 12th proc cycle (1/min)
docker_interval_s = 15
docker_enabled = true
system_interval_s = 15       # root/system processes via /bin/ps (~40 ms CPU per call)
system_escalate_gb = 1.0     # ... and their footprint via top when one exceeds this (or under pressure)
proc_budget_s = 10           # stop a process walk after this long (keeps samples flowing while swapping)

[collect.interesting]
# full detail only for processes above thresholds (or attributed to a job)
min_cpu_percent = 1.0
min_rss_mb = 200

[privacy]
argv_level = "category"     # "category" (default) | "normalized" (opt-in) | "none"
store_cmdline = false        # requires explicit opt-in
redact_patterns = []         # extra regexes; matched values replaced with [REDACTED]

[storage]
retention_days_samples = 14
retention_days_jobs = 90
max_db_mb = 2000
spool_keep_days = 7

[report]
daily_hour_local = 7

[limiter]
max_runs = 8                 # pytest-guard: concurrent pytest runs (invocations), all sessions
max_workers = 2              # pytest-guard: xdist workers allowed per run
mode = "rejecting"           # the guard denies; agents retry after a back-off
backoff_window_min = 15      # rejection -> next job in the same session within this window

[guards]
# Limits for the guards outside agentprof; written to guards.env, which the guards read.
pytest_max_load_per_cpu = 3  # pytest-guard: refuse pytest at 1-minute load >= this x CPUs
pytest_total_max_gb = 16     # pytest-guard: refuse when all pytest runs together hold this many GB
build_max_dotnet = 3         # build-guard: concurrent dotnet build/test/publish commands
build_max_node = 4           # build-guard: concurrent heavy node tools (tsc, ng test, jest, ...)
build_max_load_per_cpu = 3   # build-guard: refuse builds at 1-minute load >= this x CPUs
memcap_cap_gb = 16.0         # memcap: stop a test run that grows past this many GB
memcap_pressure_cap_gb = 8.0 # memcap: ... or past this many GB while memory pressure is up
memcap_min_kill_gb = 4.0     # `memcap kill` refuses processes smaller than this
grep_max_mb = 2048           # grep-guard: stop a grep that uses more than this many MB

[runaway]
# A group = a root process + same-family descendants (a pytest run and its xdist workers).
track_min_gb = 1.0           # groups smaller than this are ignored
spike_gb = 16.0              # flag any group reaching this combined footprint
spike_window_min = 10        # half of spike_gb -> spike_gb within this long -> "spike"
spike_rate_gb_per_min = 1.5  #   ... or an average growth at least this fast -> "spike"
leak_min_gb = 4.0            # "leak": at least this big,
leak_age_min = 20            #   running at least this long,
leak_growth_gb = 2.0         #   and grown this much since first tracked
incident_merge_gap_s = 120   # pressure stretches closer than this form one incident
incident_cpu_percent = 90    # an incident also starts when CPU averages this much ...
incident_cpu_window_s = 180  #   ... over this many seconds

[watch]
# Early warning for system daemons that grow until apps cannot open (fseventsd, 2026-11-18).
daemons = { fseventsd = 3.0 }  # name -> warning size in GB (replaces the whole map)
renotify_step_gb = 2.0       # warn again for every further 2 GB of growth
clear_ratio = 0.8            # the warning clears below 80% of the line
notify = true                # macOS notification on each warning (log + status regardless)

[pileup]
# Early warning for many copies of one program (Azure CLI calls that never finished: ~300 at once,
# 68 GB of swap, 2026-12-05 and 2026-12-07). Baseline = lowest count over the window.
growth = 30                  # warn at this many more processes than the baseline ...
min_age_s = 180              #   ... with at least that many older than this (stuck ones never end)
min_copy_mb = 100            #   ... the extra copies averaging this much
min_total_gb = 2.0           #   ... and using at least this much together
window_min = 30              # how far back the baseline looks
renotify_factor = 1.5        # warn again each time the pile grows by this factor
notify = true                # macOS notification with the commands involved

[disk]
# Free space on the data volume (the disk filled to 98% on 2026-12-04 and Docker stopped).
path = "~"                   # any path on the volume to watch
warn_gb = 100.0              # under this: warn
clean_gb = 50.0              # under this: also run `agentprof cleanup --auto` (caches only)
urgent_gb = 20.0             # under this: also list removable worktrees and ask before removing
clear_margin_gb = 5.0        # a level clears this far above its line
auto_clean = true            # false: warn only, never clean
cooldown_h = 6.0             # at most one automatic cleanup per 6 h (a worse level skips this)
notify = true
worktree_roots = []          # e.g. ["~/code/myrepo"]: folders whose git worktrees may be listed
worktree_min_age_days = 7.0  # only worktrees with no activity (commit, checkout) for this long
session_dirs = ["~/.claude/sessions"]  # session files with a "cwd": that folder counts as in use

[steward]
# Actions agentprof takes on its own. Modes: "off", "dry-run" (log and notify what it would do),
# "on". `agentprof steward off` stops them all; `agentprof actions` lists what was done.
notify = true                # macOS notification for each action

[steward.fseventsd]
# Restart fseventsd (macOS starts a fresh one at once) when it holds memory under pressure.
# Needs the sudoers rule for exactly `/usr/bin/killall fseventsd` (see README).
mode = "dry-run"             # off | dry-run | on
over_gb = 3.0                # restart only when fseventsd holds at least this many GB ...
pressure_minutes = 10        # ... and memory pressure has been at warning or worse this long
cooldown_min = 120           # at most one restart per 2 hours
max_per_day = 3              # and at most this many in 24 hours

[steward.docker_context]
# Put the docker CLI back on this context when something (a Docker Desktop launch) changed it.
mode = "dry-run"             # off | dry-run | on
context = "dockerbox"        # the context that should be in use
check_every_s = 60           # how often to look
cooldown_min = 15            # at most one switch per 15 minutes
max_per_day = 10

[steward.compiler_servers]
# Shut down idle C# compiler servers and MSBuild nodes (they start again on the next build).
mode = "dry-run"             # off | dry-run | on
min_gb = 4.0                 # only servers holding at least this many GB ...
idle_minutes = 10            # ... that used no CPU this long ...
only_under_pressure = true   # ... while memory pressure is at warning or worse ...
check_every_s = 60           # ... and no build or test is running anywhere
cooldown_min = 30
max_per_day = 12

[steward.docker_box]
# Keep the remote Docker box link up: restart the forwarder after repeated failed probes.
mode = "off"                 # off | dry-run | on (needs a remote docker context)
context = ""                 # "" = the context [steward.docker_context] keeps, e.g. "dockerbox"
launch_agent = ""            # the forwarder's LaunchAgent to restart, e.g. "local.dockerbox-portfwd"
master_pattern = ""          # pgrep -f pattern for its SSH master, to count channels ("" = skip)
check_every_s = 60
failures = 3                 # failed probes in a row before a restart
warn_channels = 150          # a finding when the master holds this many docker.sock channels
cooldown_min = 15
max_per_day = 10

[steward.hung_tests]
# Stop test runs (any language) whose session is gone and that stopped working; they hold a
# test-guard slot until they end. The whole run goes: SIGTERM, then SIGKILL after grace_s.
mode = "dry-run"             # off | dry-run | on
idle_minutes = 30            # no CPU used by the whole run this long ...
min_age_hours = 2            # ... started at least this long ago ...
grace_s = 5                  # ... and its parent chain reaches launchd (session gone)
check_every_s = 120
cooldown_min = 5             # per run
max_per_day = 3              # tries per run
max_runs_per_day = 5         # runs stopped per day, all together
# Not judged hung: watch modes, report servers, Gradle/Bazel (their work runs in a daemon),
# anything launchd runs as a job, or a run whose session (terminal, agent) is still open.
# A run left on purpose (`nohup ... &`, then the terminal closed) does count as orphaned;
# the idle and age conditions protect it while it still works.

[steward.spotlight]
# Check that Spotlight is not indexing these folders (report only; exclude them in System
# Settings > Spotlight > Search Privacy, because macOS ignores .metadata_never_index).
mode = "on"                  # off | on
exclude = []                 # folders that should not be indexed, e.g. ["~/code/bigrepo"]
check_every_h = 6            # how often to check

[health]
# What `agentprof watch` and the collector's health banners flag. A finding raises one banner
# when it appears and stays in `agentprof status` until it clears.
banners = true               # macOS notification when a finding appears
stale_sample_s = 120         # newest sample older than this: the collector is stuck
load_per_cpu = 2.0           # 5-minute load at or above this many per CPU
swap_gb = 16.0               # swap in use at or above this many GB
compressed_gb = 24.0         # memory held by the compressor at or above this many GB
pressure_minutes = 15        # memory pressure at warning or worse this long (also while ongoing)
runaway_gb = 12.0            # a runaway group at or above this size (compiles reach ~8.7 GB)
refusals_per_30min = 10      # one session refused by the guards this often per 30 minutes
memcap_log = "~/Library/Logs/memcap.log"  # memcap's log (`agentprof watch` reads its stops)

[roles]
# Extra rules for process roles (`agentprof roles`), tried before the built-in packs. Example:
# [[roles.rules]]
# role = "test-run"          # agent test-run compile build build-server language-server install
#                            # dev-server search container-vm system other
# programs = ["ward"]        # program names (lowercase, no extension), or paths = ["/my/tool/"]
# subs = []                  # optional: the first word after the program, e.g. ["test"]
# ecosystem = "python"
rules = []

[outcome]
infra_exit_codes = [126, 127]
cancel_signals = ["SIGINT", "SIGTERM", "SIGHUP", "SIGKILL", "SIGQUIT"]

[outcome.category_exit_codes.pytest]
"2" = "cancelled"            # pytest: interrupted
"3" = "infra_failure"        # pytest: internal error
"4" = "infra_failure"        # pytest: usage error

[categories.extra]
# map a tool basename to a category, e.g. runtests = "pytest"
"""


def write_default(path: Path | None = None) -> Path:
    path = path or paths.config_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_TOML, encoding="utf-8")
    return path
