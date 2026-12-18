"""Disk cleanup: the one place agentprof deletes anything outside its own data directory
(``agentprof cleanup``). The collector never imports this module; it starts it as a separate
process (see ``cleanup_ipc.py``).

Two kinds of work, kept apart on purpose:

* **Cache steps** clear tool caches that rebuild themselves on next use (Homebrew downloads and
  old versions, npm's download cache, NuGet packages, uv's unused entries, VS Code's cached
  extension installers, Docker build cache and unused images). Each uses the tool's own cleanup
  command where one exists, re-checks right before it runs that the tool is not busy (a build,
  install, test or running app), and has a timeout. The collector starts these automatically
  below ``disk.clean_gb`` free. Never touched: Docker volumes, npm's ``_npx`` (live MCP servers
  run from it), anything holding user data.
* **Worktrees** under ``disk.worktree_roots`` are only ever *listed* automatically (below
  ``disk.urgent_gb``) and announced by notification. Removing them takes an explicit
  ``agentprof cleanup --worktrees``, which shows the list, asks, and re-checks each one right
  before removing it with ``git worktree remove`` (never ``--force``). A worktree qualifies only
  if: it has no uncommitted or untracked changes; no ignored files other than rebuildable ones
  (``node_modules``, ``.venv``, ``bin``/``obj`` and the like; a ``.env`` or local database
  blocks it); every commit is on a remote; nothing happened in it (commit, checkout, index
  change) for ``worktree_min_age_days``; it is not locked; no process has its working directory
  inside it and no Claude Code session was started there; and its name is not on the keep list.
  If any check cannot be made (``lsof`` fails, ``git`` errors), the worktree is kept. Branches
  and commits stay in the main repository.

"In use" means a process working directory or a session folder: an editor window or a Docker
bind mount on a worktree is not seen, which is why removal always asks first.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from agentprof import clock, paths
from agentprof.cleanup_ipc import CleanupLock, Locked, new_run_id, write_inbox
from agentprof.config import DiskConfig
from agentprof.sampler.diskwatch import GIB, read_disk

__all__ = ["CleanupLock", "Locked"]  # re-exported for the CLI

# launchd starts the collector with a minimal PATH; tools live in these.
EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/local/share/dotnet", "~/.local/bin")
VSCODE_VSIX = "~/Library/Application Support/Code/CachedExtensionVSIXs"

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class Step:
    name: str
    label: str
    argv: tuple[str, ...] = ()  # empty: a built-in action (see _ACTIONS)
    busy: str | None = None  # regex over `ps -axo args=` lines: skip while one matches ...
    busy_ignore: str | None = None  # ... unless that line also matches this
    timeout_s: float = 600.0
    needs_docker: bool = False


# Editors keep long-lived dotnet language servers running; they do not stop a NuGet clear.
_DOTNET_IDE = r"CodeAnalysis\.LanguageServer|/\.vscode/extensions/|/Application Support/Code/"

STEPS: tuple[Step, ...] = (
    Step("brew", "Homebrew old versions and downloads", ("brew", "cleanup", "-s"),
         busy=r"\bbrew(\.sh|\.rb)? (install|upgrade|reinstall|bundle|update)\b"),
    Step("npm", "npm download cache (not _npx)", ("npm", "cache", "clean", "--force"),
         busy=r"\b(npm|npm-cli\.js|pnpm|yarn)(\.c?js)? (install|ci|i|add)\b"),
    Step("nuget", "NuGet package caches", ("dotnet", "nuget", "locals", "all", "--clear"),
         busy=r"(^|/)dotnet(\s|$)|MSBuild\.dll|VBCSCompiler|testhost", busy_ignore=_DOTNET_IDE),
    Step("uv", "uv cache entries no project uses", ("uv", "cache", "prune"), timeout_s=300),
    Step("vscode_vsix", "VS Code cached extension installers"),
    Step("docker_builder", "Docker build cache", ("docker", "builder", "prune", "-af"),
         busy=r"\bdocker(-compose| compose)? (build|up)\b|\bbuildx (build|bake)\b",
         needs_docker=True),
    Step("docker_images", "Docker images no container uses", ("docker", "image", "prune", "-af"),
         busy=r"\bdocker(-compose| compose)? (pull|build|up|run|create)\b|\bbuildx (build|bake)\b",
         needs_docker=True),
)  # fmt: skip


def _env() -> dict[str, str]:
    """The caller's environment minus GIT_* (a stray GIT_DIR would point every check at the
    wrong repository), with the usual tool directories on PATH."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    extra = [os.path.expanduser(p) for p in EXTRA_PATH]
    env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "/usr/bin:/bin")])
    return env


def which(tool: str) -> str | None:
    return shutil.which(tool, path=_env()["PATH"])


def _run(argv, *, timeout: float, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd,
        env=_env(),
        stdin=subprocess.DEVNULL,
    )


def _ps_args(run: Runner = _run) -> str:
    try:
        return run(["/bin/ps", "-axo", "args="], timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def is_busy(step: Step, ps: str) -> bool:
    if not step.busy:
        return False
    for line in ps.splitlines():
        if re.search(step.busy, line) and not (
            step.busy_ignore and re.search(step.busy_ignore, line)
        ):
            return True
    return False


def _docker_up(run: Runner = _run) -> bool:
    if which("docker") is None:
        return False
    try:
        return run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _clear_dir_contents(path: str) -> None:
    d = Path(os.path.expanduser(path))
    if not d.is_dir():
        return
    for child in d.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


_ACTIONS: dict[str, Callable[[], None]] = {
    "vscode_vsix": lambda: _clear_dir_contents(VSCODE_VSIX),
}


@dataclass
class StepResult:
    name: str
    label: str
    status: str  # done | failed | skipped_busy | skipped_missing | would_run
    freed_u64: int = 0  # approximate: change in volume free space while the step ran
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "status": self.status,
            "freed_u64": self.freed_u64,
            "detail": self.detail,
        }


def _free(reader: Callable[[str], object], path: str) -> int | None:
    try:
        return reader(path).free_u64  # type: ignore[attr-defined]
    except OSError:
        return None


def run_cache_steps(
    disk_path: str,
    *,
    dry_run: bool = False,
    steps: tuple[Step, ...] = STEPS,
    run: Runner = _run,
    reader: Callable[[str], object] = read_disk,
    docker_up: Callable[[], bool] | None = None,
    on_result: Callable[[StepResult], None] | None = None,
) -> list[StepResult]:
    """Run (or, with ``dry_run``, check) each cache step in order. Busy tools are re-checked
    right before each step, since earlier steps can take minutes."""
    docker_ok: bool | None = None
    out: list[StepResult] = []

    def add(r: StepResult) -> None:
        out.append(r)
        if on_result is not None:
            on_result(r)

    for s in steps:
        if s.argv and which(s.argv[0]) is None:
            add(StepResult(s.name, s.label, "skipped_missing", detail=f"{s.argv[0]} not found"))
            continue
        if s.needs_docker:
            if docker_ok is None:
                docker_ok = docker_up() if docker_up is not None else _docker_up(run)
            if not docker_ok:
                add(StepResult(s.name, s.label, "skipped_missing", detail="docker not running"))
                continue
        if is_busy(s, _ps_args(run)):
            add(StepResult(s.name, s.label, "skipped_busy", detail="tool in use"))
            continue
        if dry_run:
            add(StepResult(s.name, s.label, "would_run", detail=" ".join(s.argv) or "built-in"))
            continue
        before = _free(reader, disk_path)
        try:
            if s.argv:
                cp = run(s.argv, timeout=s.timeout_s)
                ok = cp.returncode == 0
                tail = ((cp.stderr or "").strip().splitlines() or [""])[-1][:200]
            else:
                _ACTIONS[s.name]()
                ok, tail = True, ""
        except subprocess.TimeoutExpired:
            ok, tail = False, f"timed out after {s.timeout_s:.0f} s"
        except (OSError, subprocess.SubprocessError) as exc:
            ok, tail = False, repr(exc)[:200]
        after = _free(reader, disk_path)
        freed = max(after - before, 0) if before is not None and after is not None else 0
        add(StepResult(s.name, s.label, "done" if ok else "failed", freed, "" if ok else tail))
    return out


# ------------------------------------------------------------------------------- worktrees
# Ignored paths that rebuild themselves; any other ignored file (.env, a local DB) keeps the
# worktree, because `git worktree remove` deletes ignored files without asking.
REBUILDABLE = {
    "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache",
    ".mypy_cache", ".tox", "dist", "build", "bin", "obj", ".next", ".turbo", ".parcel-cache",
    "coverage", "htmlcov", ".coverage", "target", ".gradle", ".DS_Store", ".eslintcache",
    ".nyc_output", "storybook-static", ".svelte-kit", ".angular", ".cache",
}  # fmt: skip
REBUILDABLE_SUFFIXES = (".pyc", ".pyo", ".egg-info/", ".egg-info", ".tsbuildinfo", ".log")


@dataclass
class Worktree:
    name: str
    path: str
    main_repo: str
    branch: str
    last_activity_utc: str
    size_u64: int = 0
    reasons: list[str] = field(default_factory=list)  # why it is NOT a candidate (empty: it is)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "main_repo": self.main_repo,
            "branch": self.branch,
            "last_activity_utc": self.last_activity_utc,
            "size_u64": self.size_u64,
            "reasons": self.reasons,
        }


def _fold(s: str) -> str:
    """APFS is case-insensitive by default: compare paths and names without case on macOS."""
    return s.casefold() if sys.platform == "darwin" else s


def keep_names(root: Path) -> set[str]:
    names: set[str] = set()
    for f in (paths.worktree_keep_file(), root / ".worktree-keep"):
        try:
            for line in f.read_text().splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    names.add(_fold(line.rstrip("/").split("/")[-1]))
        except OSError:
            pass
    return names


def in_use_dirs(cfg: DiskConfig, run: Runner = _run) -> list[str] | None:
    """Working directories of every process we can see, plus the folders Claude Code sessions
    were started in. ``None`` when ``lsof`` fails: callers must then treat everything as in
    use rather than as idle."""
    dirs: set[str] = set()
    try:
        cp = run(["/usr/sbin/lsof", "-a", "-d", "cwd", "-Fn"], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    found = [line[1:] for line in cp.stdout.splitlines() if line.startswith("n/")]
    if not found:  # lsof always sees at least our own shell's cwd
        return None
    dirs.update(found)
    import json

    for raw in cfg.session_dirs:
        for f in Path(os.path.expanduser(raw)).glob("*.json"):
            try:
                cwd = json.loads(f.read_text()).get("cwd")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(cwd, str) and cwd:
                dirs.add(cwd)
    return [_fold(os.path.realpath(d)) for d in dirs]


def _inside(path: str, dirs: list[str]) -> bool:
    p = _fold(os.path.realpath(path))
    return any(d == p or d.startswith(p + os.sep) for d in dirs)


def _git(path: str, *args: str, run: Runner = _run) -> str | None:
    """Read-only git: ``--no-optional-locks`` keeps it from refreshing the user's index."""
    try:
        cp = run(["git", "--no-optional-locks", "-C", path, *args], timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return cp.stdout.strip() if cp.returncode == 0 else None


def _gitdir(wt: Path) -> Path | None:
    """The worktree's admin dir (``<main>/.git/worktrees/<name>``) from its ``.git`` file;
    relative paths (``worktree.useRelativePaths``) resolve against the worktree."""
    try:
        text = (wt / ".git").read_text().strip()
    except OSError:
        return None
    m = re.match(r"gitdir:\s*(.+)$", text)
    if not m:
        return None
    gd = Path(m.group(1))
    gd = gd if gd.is_absolute() else (wt / gd)
    gd = Path(os.path.normpath(gd))
    return gd if gd.parent.name == "worktrees" and gd.parent.parent.name == ".git" else None


def _last_reflog_epoch(path: Path) -> float | None:
    """Time written on the last entry of a reflog (``<old> <new> <name> <email> <epoch> <tz>\\t<msg>``);
    ``None`` if the file is missing or its last line does not parse."""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.strip():
            parts = line.split("\t", 1)[0].rsplit(" ", 2)
            if len(parts) == 3 and parts[1].isdigit():
                return float(parts[1])
            return None
    return None


def _activity_epoch(gitdir: Path, commit_ct: float | None) -> float | None:
    """Newest of the last commit and the last entry in the worktree's own HEAD reflog, so a
    worktree checked out yesterday on an old commit counts as active.

    Reads the time written on the reflog entry, not file dates: git housekeeping (``git gc``,
    ``git reflog expire``) rewrites every worktree's ``logs/HEAD`` without adding an entry, and
    ``git status`` rewrites ``index``. On 2026-12-09 one such pass at 17:17 UTC gave 485 of 818
    worktrees a fresh file date, so none looked old enough to offer while the disk was at urgent.
    Staged or edited files are caught by the uncommitted-changes check instead. Falls back to
    the HEAD and reflog file dates only when the reflog has no readable entry."""
    times = [commit_ct] if commit_ct is not None else []
    entry = _last_reflog_epoch(gitdir / "logs" / "HEAD")
    if entry is not None:
        times.append(entry)
    else:
        for name in ("HEAD", "logs/HEAD"):
            try:
                times.append((gitdir / name).stat().st_mtime)
            except OSError:
                pass
    return max(times) if times else None


def _ignored_blockers(entries: str) -> list[str]:
    out: list[str] = []
    for e in sorted({e.strip() for e in entries.splitlines() if e.strip()}):
        if any(o.endswith("/") and e.startswith(o) for o in out):
            continue  # inside a folder already listed
        parts = [p for p in e.rstrip("/").split("/") if p]
        if any(p in REBUILDABLE for p in parts) or e.endswith(REBUILDABLE_SUFFIXES):
            continue
        out.append(e)
    return out


def check_worktree(
    wt: Path, *, cfg: DiskConfig, keep: set[str], busy_dirs: list[str] | None, now: float,
    run: Runner = _run, quick: bool = False,
) -> Worktree | None:  # fmt: skip
    """Describe one folder; ``None`` if it is not a linked git worktree. Cheap checks run
    first; with ``quick``, the git status/ignored/push checks are skipped once a reason is
    already known."""
    gitdir = _gitdir(wt)
    if gitdir is None:
        return None
    p = str(wt)
    main = str(gitdir.parent.parent.parent)
    ct_raw = _git(p, "log", "-1", "--format=%ct", run=run)
    commit_ct = float(ct_raw) if ct_raw and ct_raw.isdigit() else None
    activity = _activity_epoch(gitdir, commit_ct)  # before any git command touches the index
    branch = _git(p, "rev-parse", "--abbrev-ref", "HEAD", run=run) or "?"
    w = Worktree(wt.name, p, main, branch, clock.utc_from_epoch(activity) if activity else "")
    if _fold(wt.name) in keep:
        w.reasons.append("on keep list")
    if busy_dirs is None:
        w.reasons.append("could not check use")
    elif _inside(p, busy_dirs):
        w.reasons.append("in use")
    if (gitdir / "locked").exists():
        w.reasons.append("locked")
    if activity is None:
        w.reasons.append("no activity date")
    elif now - activity < cfg.worktree_min_age_days * 86400:
        w.reasons.append("recent activity")
    if quick and w.reasons:
        return w
    status = _git(p, "status", "--porcelain", "--untracked-files=all", run=run)
    if status is None:
        w.reasons.append("git status failed")
    elif status:
        w.reasons.append("uncommitted changes")
    ignored = _git(p, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory",
                   run=run)  # fmt: skip
    if ignored is None:
        w.reasons.append("could not list ignored files")
    else:
        blockers = _ignored_blockers(ignored)
        if blockers:
            more = f" (+{len(blockers) - 3})" if len(blockers) > 3 else ""
            w.reasons.append("ignored files: " + ", ".join(blockers[:3]) + more)
    unpushed = _git(p, "rev-list", "--count", "HEAD", "--not", "--remotes", run=run)
    if unpushed is None or not unpushed.isdigit():
        w.reasons.append("could not check pushes")
    elif int(unpushed):
        w.reasons.append(f"{unpushed} unpushed commit(s)")
    return w


def dir_size(path: str, run: Runner = _run) -> int:
    try:
        out = run(["/usr/bin/du", "-sk", path], timeout=300).stdout.split()
        return int(out[0]) * 1024 if out and out[0].isdigit() else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def _roots(cfg: DiskConfig) -> list[Path]:
    return [Path(os.path.expanduser(r)) for r in cfg.worktree_roots]


def find_worktrees(
    cfg: DiskConfig,
    *,
    run: Runner = _run,
    now: float | None = None,
    sizes: bool = True,
    quick: bool = False,
) -> list[Worktree]:
    """Every linked worktree directly under each root; candidates have no ``reasons``."""
    now = time.time() if now is None else now
    busy = in_use_dirs(cfg, run)
    found: list[Worktree] = []
    for root in _roots(cfg):
        try:
            entries = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            continue
        keep = keep_names(root)
        for wt in entries:
            w = check_worktree(wt, cfg=cfg, keep=keep, busy_dirs=busy, now=now, run=run,
                               quick=quick)  # fmt: skip
            if w is None:
                continue
            if sizes and not w.reasons:
                w.size_u64 = dir_size(w.path, run)
            found.append(w)
    return found


def remove_worktrees(
    cfg: DiskConfig, wt_paths: list[str], *, run: Runner = _run, now: float | None = None
) -> list[dict]:
    """Remove each listed worktree (by path) after re-checking everything, including whether
    it is in use, right before removing it. Never forces; only paths under a configured root."""
    roots = [_fold(os.path.realpath(r)) for r in _roots(cfg)]
    results: list[dict] = []
    for raw in wt_paths:
        wt = Path(raw)
        name = wt.name
        parent = _fold(os.path.realpath(wt.parent))
        if parent not in roots or wt.is_symlink() or not wt.is_dir():
            results.append({"name": name, "status": "skipped", "detail": "not under a root"})
            continue
        size = dir_size(str(wt), run)  # before the re-check, so the re-check is the last word
        w = check_worktree(
            wt, cfg=cfg, keep=keep_names(wt.parent), busy_dirs=in_use_dirs(cfg, run),
            now=time.time() if now is None else now, run=run,
        )  # fmt: skip
        if w is None:
            results.append({"name": name, "status": "skipped", "detail": "not a worktree"})
            continue
        if w.reasons:
            results.append({"name": name, "status": "skipped", "detail": ", ".join(w.reasons)})
            continue
        try:
            cp = run(["git", "-C", w.main_repo, "worktree", "remove", w.path], timeout=600)
            ok, detail = cp.returncode == 0, (cp.stderr or "").strip()[:200]
        except (OSError, subprocess.SubprocessError) as exc:
            ok, detail = False, repr(exc)[:200]
        results.append(
            {
                "name": name,
                "status": "removed" if ok else "failed",
                "freed_u64": size if ok else 0,
                "detail": "" if ok else detail,
            }
        )
    return results


# ------------------------------------------------------------------------------- automatic run
def run_auto(
    cfg: DiskConfig,
    level: str,
    *,
    run_id: str | None = None,
    run: Runner = _run,
    notify: Callable[[str, str], None] | None = None,
) -> dict:
    """The collector-started run: caches, plus (at ``urgent``) a count of worktrees that could
    go. Never removes worktrees. Always leaves a summary in the inbox, also when it fails."""
    summary: dict = {
        "id": run_id or new_run_id(),
        "started_utc": clock.utc_now(),
        "finished_utc": None,
        "level": level,
        "steps": [],
        "freed_u64": 0,
        "error": None,
    }
    try:
        summary["free_before_u64"] = _free(read_disk, cfg.path)
        if not (cfg.enabled and cfg.auto_clean):
            summary["error"] = "automatic cleanup is turned off in config"
            return summary

        def record(r: StepResult) -> None:
            summary["steps"].append(r.as_dict())
            summary["freed_u64"] += r.freed_u64

        run_cache_steps(cfg.path, run=run, on_result=record)
        if level == "urgent" and cfg.worktree_roots:
            cands = [
                w for w in find_worktrees(cfg, run=run, sizes=False, quick=True) if not w.reasons
            ]
            summary["worktree_candidates"] = [w.name for w in cands]
    except Exception as exc:
        summary["error"] = repr(exc)[:300]
    finally:
        summary["free_after_u64"] = _free(read_disk, cfg.path)
        summary["finished_utc"] = clock.utc_now()
        write_inbox(summary)
        if notify is not None and not summary["error"]:
            try:
                notify(*auto_note(summary))
            except Exception:
                pass
    return summary


def auto_note(summary: dict) -> tuple[str, str]:
    freed = (summary.get("freed_u64") or 0) / GIB
    free = (summary.get("free_after_u64") or 0) / GIB
    title = f"Disk cleanup freed about {freed:.1f} GB ({free:.0f} GB free)"
    skipped = [s["name"] for s in summary.get("steps", []) if s["status"] == "skipped_busy"]
    message = "Cleared caches that rebuild themselves."
    if skipped:
        message += f" Skipped while in use: {', '.join(skipped)}."
    n = len(summary.get("worktree_candidates") or [])
    if n:
        message += f" {n} old worktree(s) could go: run `agentprof cleanup --worktrees`."
    return title, message
