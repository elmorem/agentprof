"""Disk cleanup: the one place agentprof deletes anything (``agentprof cleanup``).

Two kinds of work, kept apart on purpose:

* **Cache steps** clear tool caches that rebuild themselves on next use (Homebrew downloads and
  old versions, npm's download cache, NuGet packages, uv's unused entries, VS Code's cached
  extension installers, Docker build cache and unused images). Each uses the tool's own cleanup
  command where one exists, is skipped while that tool is busy (a running build, install or
  test), and has a timeout. The collector starts these automatically below ``disk.clean_gb``
  free (``--auto``), in this separate low-priority process, so the 5 s sampling cycle never
  waits on them. Never touched: Docker volumes, npm's ``_npx`` (live MCP servers run from it),
  anything with user data in it.
* **Worktrees** under ``disk.worktree_roots`` are only ever *listed* automatically (below
  ``disk.urgent_gb``) and announced by notification. Removing them takes an explicit
  ``agentprof cleanup --worktrees``, which shows the list, asks, re-checks each one right before
  removing it and uses ``git worktree remove`` (which itself refuses a folder with changes).
  A candidate must be clean, have every commit on a remote, have no commit for
  ``worktree_min_age_days``, not be any process's working directory or a Claude Code session's
  folder, and not be named in ``worktree-keep.txt`` (or the root's ``.worktree-keep``). Branches
  and commits stay in the main repository.

An automatic run drops a JSON summary into ``cleanup-inbox/``; the collector, the single DB
writer, logs it. Runs never overlap (``cleanup.lock``).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from agentprof import clock, paths
from agentprof.config import DiskConfig
from agentprof.sampler.diskwatch import GIB, read_disk

# launchd starts the collector with a minimal PATH; tools live in these.
EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/local/share/dotnet", "~/.local/bin")
VSCODE_VSIX = "~/Library/Application Support/Code/CachedExtensionVSIXs"

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class Step:
    name: str
    label: str
    argv: tuple[str, ...] = ()  # empty: a built-in action (see _ACTIONS)
    busy: str | None = None  # regex over `ps -axo args=`: skip while it matches
    timeout_s: float = 600.0
    needs_docker: bool = False


STEPS: tuple[Step, ...] = (
    Step("brew", "Homebrew old versions and downloads", ("brew", "cleanup", "-s"),
         busy=r"\bbrew (install|upgrade|reinstall|bundle)\b"),
    Step("npm", "npm download cache (not _npx)", ("npm", "cache", "clean", "--force"),
         busy=r"\bnpm (install|ci|i)\b|\bpnpm install\b"),
    Step("nuget", "NuGet package caches", ("dotnet", "nuget", "locals", "all", "--clear"),
         busy=r"\bdotnet (build|test|restore|run|publish|pack)\b|MSBuild\.dll|VBCSCompiler"),
    Step("uv", "uv cache entries no project uses", ("uv", "cache", "prune"), timeout_s=300),
    Step("vscode_vsix", "VS Code cached extension installers"),
    Step("docker_builder", "Docker build cache", ("docker", "builder", "prune", "-af"),
         busy=r"\bdocker (build|buildx build|compose build)\b", needs_docker=True),
    Step("docker_images", "Docker images no container uses", ("docker", "image", "prune", "-af"),
         busy=r"\bdocker (pull|build|buildx build|compose (up|pull|build))\b", needs_docker=True),
)  # fmt: skip


def _env() -> dict[str, str]:
    env = dict(os.environ)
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
    freed_u64: int = 0
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "status": self.status,
            "freed_u64": self.freed_u64,
            "detail": self.detail,
        }


def run_cache_steps(
    disk_path: str,
    *,
    dry_run: bool = False,
    steps: tuple[Step, ...] = STEPS,
    run: Runner = _run,
    reader: Callable[[str], object] = read_disk,
    docker_up: Callable[[], bool] | None = None,
) -> list[StepResult]:
    """Run (or, with ``dry_run``, check) each cache step in order."""
    ps = _ps_args(run)
    docker_ok: bool | None = None
    out: list[StepResult] = []
    for s in steps:
        if s.argv and which(s.argv[0]) is None:
            out.append(
                StepResult(s.name, s.label, "skipped_missing", detail=f"{s.argv[0]} not found")
            )
            continue
        if s.needs_docker:
            if docker_ok is None:
                docker_ok = docker_up() if docker_up is not None else _docker_up(run)
            if not docker_ok:
                out.append(
                    StepResult(s.name, s.label, "skipped_missing", detail="docker not running")
                )
                continue
        if s.busy and re.search(s.busy, ps):
            out.append(StepResult(s.name, s.label, "skipped_busy", detail="tool in use"))
            continue
        if dry_run:
            out.append(
                StepResult(s.name, s.label, "would_run", detail=" ".join(s.argv) or "built-in")
            )
            continue
        before = reader(disk_path).free_u64  # type: ignore[attr-defined]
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
        after = reader(disk_path).free_u64  # type: ignore[attr-defined]
        out.append(
            StepResult(
                s.name,
                s.label,
                "done" if ok else "failed",
                max(after - before, 0),
                "" if ok else tail,
            )
        )
    return out


# ------------------------------------------------------------------------------- worktrees
@dataclass
class Worktree:
    name: str
    path: str
    main_repo: str
    branch: str
    last_commit_utc: str
    size_u64: int = 0
    reasons: list[str] = field(default_factory=list)  # why it is NOT a candidate (empty: it is)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "main_repo": self.main_repo,
            "branch": self.branch,
            "last_commit_utc": self.last_commit_utc,
            "size_u64": self.size_u64,
            "reasons": self.reasons,
        }


def keep_names(root: Path) -> set[str]:
    names: set[str] = set()
    for f in (paths.worktree_keep_file(), root / ".worktree-keep"):
        try:
            for line in f.read_text().splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    names.add(line.rstrip("/").split("/")[-1])
        except OSError:
            pass
    return names


def in_use_dirs(run: Runner = _run) -> list[str]:
    """Working directories of every process we can see, plus Claude Code session folders."""
    dirs: set[str] = set()
    try:
        out = run(["/usr/sbin/lsof", "-a", "-d", "cwd", "-Fn"], timeout=30).stdout
        dirs.update(line[1:] for line in out.splitlines() if line.startswith("n/"))
    except (OSError, subprocess.SubprocessError):
        pass
    for f in (Path.home() / ".claude" / "sessions").glob("*.json"):
        try:
            cwd = json.loads(f.read_text()).get("cwd")
        except (OSError, ValueError):
            continue
        if isinstance(cwd, str) and cwd:
            dirs.add(cwd)
    return [os.path.realpath(d) for d in dirs]


def _inside(path: str, dirs: list[str]) -> bool:
    p = os.path.realpath(path)
    return any(d == p or d.startswith(p + os.sep) for d in dirs)


def _git(path: str, *args: str, run: Runner = _run) -> str | None:
    try:
        cp = run(["git", "-C", path, *args], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return cp.stdout.strip() if cp.returncode == 0 else None


def _main_repo(wt: Path) -> str | None:
    try:
        text = (wt / ".git").read_text()
    except OSError:
        return None
    m = re.match(r"gitdir:\s*(.+?)/\.git/worktrees/[^/\n]+\s*$", text.strip())
    return m.group(1) if m else None


def check_worktree(
    wt: Path, *, min_age_days: float, keep: set[str], busy_dirs: list[str], now: float,
    run: Runner = _run,
) -> Worktree | None:  # fmt: skip
    """Describe one folder; ``None`` if it is not a linked git worktree."""
    main = _main_repo(wt)
    if main is None:
        return None
    p = str(wt)
    branch = _git(p, "rev-parse", "--abbrev-ref", "HEAD", run=run) or "?"
    ct = _git(p, "log", "-1", "--format=%ct", run=run)
    last = clock.utc_from_epoch(float(ct)) if ct and ct.isdigit() else ""
    w = Worktree(wt.name, p, main, branch, last)
    if wt.name in keep:
        w.reasons.append("on keep list")
    if _inside(p, busy_dirs):
        w.reasons.append("in use")
    status = _git(p, "status", "--porcelain", run=run)
    if status is None:
        w.reasons.append("git status failed")
    elif status:
        w.reasons.append("uncommitted changes")
    unpushed = _git(p, "rev-list", "--count", "HEAD", "--not", "--remotes", run=run)
    if unpushed is None or not unpushed.isdigit():
        w.reasons.append("could not check pushes")
    elif int(unpushed):
        w.reasons.append(f"{unpushed} unpushed commit(s)")
    if not (ct and ct.isdigit()):
        w.reasons.append("no commit date")
    elif now - float(ct) < min_age_days * 86400:
        w.reasons.append("recent commit")
    return w


def dir_size(path: str, run: Runner = _run) -> int:
    try:
        out = run(["/usr/bin/du", "-sk", path], timeout=300).stdout.split()
        return int(out[0]) * 1024 if out and out[0].isdigit() else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def find_worktrees(
    cfg: DiskConfig, *, run: Runner = _run, now: float | None = None, sizes: bool = True
) -> list[Worktree]:
    """Every linked worktree directly under each root; candidates have no ``reasons``."""
    now = time.time() if now is None else now
    busy = in_use_dirs(run)
    found: list[Worktree] = []
    for raw in cfg.worktree_roots:
        root = Path(os.path.expanduser(raw))
        if not root.is_dir():
            continue
        keep = keep_names(root)
        for wt in sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink()):
            w = check_worktree(
                wt, min_age_days=cfg.worktree_min_age_days, keep=keep, busy_dirs=busy, now=now,
                run=run,
            )  # fmt: skip
            if w is None:
                continue
            if sizes and not w.reasons:
                w.size_u64 = dir_size(w.path, run)
            found.append(w)
    return found


def remove_worktrees(
    cfg: DiskConfig, names: list[str], *, run: Runner = _run, now: float | None = None
) -> list[dict]:
    """Re-check each named worktree right before removing it; never forces."""
    now = time.time() if now is None else now
    busy = in_use_dirs(run)
    results: list[dict] = []
    wanted = set(names)
    for raw in cfg.worktree_roots:
        root = Path(os.path.expanduser(raw))
        keep = keep_names(root)
        for name in sorted(wanted):
            wt = root / name
            if not wt.is_dir():
                continue
            wanted.discard(name)
            w = check_worktree(
                wt, min_age_days=cfg.worktree_min_age_days, keep=keep, busy_dirs=busy, now=now,
                run=run,
            )  # fmt: skip
            if w is None:
                results.append({"name": name, "status": "skipped", "detail": "not a worktree"})
                continue
            if w.reasons:
                results.append({"name": name, "status": "skipped", "detail": ", ".join(w.reasons)})
                continue
            size = dir_size(w.path, run)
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
    results.extend({"name": n, "status": "skipped", "detail": "not found"} for n in sorted(wanted))
    return results


# ------------------------------------------------------------------------------- orchestration
class Locked(RuntimeError):
    pass


class CleanupLock:
    def __enter__(self):
        paths.home().mkdir(parents=True, exist_ok=True)
        self.fd = os.open(paths.cleanup_lock(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self.fd)
            raise Locked("another agentprof cleanup is running") from exc
        return self

    def __exit__(self, *_exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def cleanup_running() -> bool:
    try:
        with CleanupLock():
            return False
    except Locked:
        return True


def run_auto(
    cfg: DiskConfig,
    level: str,
    *,
    run: Runner = _run,
    notify: Callable[[str, str], None] | None = None,
) -> dict:
    """The collector-started run: caches, plus (at ``urgent``) a worktree list. Never removes
    worktrees. Writes a summary to the inbox and returns it."""
    started = clock.utc_now()
    before = read_disk(cfg.path)
    steps = run_cache_steps(cfg.path, run=run)
    summary: dict = {
        "id": f"{int(time.time() * 1000)}-{os.getpid()}",
        "started_utc": started,
        "finished_utc": None,
        "level": level,
        "free_before_u64": before.free_u64,
        "steps": [s.as_dict() for s in steps],
        "freed_u64": sum(s.freed_u64 for s in steps),
    }
    if level == "urgent" and cfg.worktree_roots:
        cands = [w for w in find_worktrees(cfg, run=run) if not w.reasons]
        summary["worktree_candidates"] = [w.name for w in cands]
        summary["worktree_candidates_u64"] = sum(w.size_u64 for w in cands)
    summary["free_after_u64"] = read_disk(cfg.path).free_u64
    summary["finished_utc"] = clock.utc_now()
    write_inbox(summary)
    if notify is not None:
        title, message = auto_note(summary)
        try:
            notify(title, message)
        except Exception:
            pass
    return summary


def auto_note(summary: dict) -> tuple[str, str]:
    freed = summary.get("freed_u64", 0) / GIB
    free = summary.get("free_after_u64", 0) / GIB
    title = f"Disk cleanup freed {freed:.1f} GB ({free:.0f} GB free)"
    skipped = [s["name"] for s in summary.get("steps", []) if s["status"] == "skipped_busy"]
    message = "Cleared caches that rebuild themselves."
    if skipped:
        message += f" Skipped while in use: {', '.join(skipped)}."
    n = len(summary.get("worktree_candidates") or [])
    if n:
        gb = summary.get("worktree_candidates_u64", 0) / GIB
        message += (
            f" {n} old worktree(s) ({gb:.0f} GB) could go: run `agentprof cleanup --worktrees`."
        )
    return title, message


def write_inbox(summary: dict) -> Path | None:
    d = paths.cleanup_inbox()
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{summary['id']}.tmp"
        tmp.write_text(json.dumps(summary))
        dest = d / f"{summary['id']}.json"
        tmp.replace(dest)
        return dest
    except OSError:
        return None


def read_inbox() -> list[tuple[Path, dict]]:
    d = paths.cleanup_inbox()
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.glob("*.json")):
        try:
            out.append((f, json.loads(f.read_text())))
        except (OSError, ValueError):
            out.append((f, {"id": f.stem, "error": "unreadable summary"}))
    return out


# --------------------------------------------------------------------------- collector side
def load_state() -> dict:
    try:
        data = json.loads(paths.cleanup_state_file().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    f = paths.cleanup_state_file()
    try:
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(f)
    except OSError:
        pass


def should_launch(cfg: DiskConfig, level: str, state: dict, now: float) -> bool:
    """Whether the collector should start an automatic run for ``level`` now."""
    from agentprof.sampler.diskwatch import LEVELS

    if not (cfg.enabled and cfg.auto_clean) or level not in ("clean", "urgent"):
        return False
    last_ts, last_level = state.get("last_start_epoch"), state.get("last_level")
    if not isinstance(last_ts, (int, float)):
        return True
    if last_level in LEVELS and LEVELS.index(level) > LEVELS.index(last_level):
        return True  # got worse since the last run: do not wait out the cooldown
    return now - last_ts >= cfg.cooldown_h * 3600


def launch_argv(level: str, python: str) -> list[str]:
    """``nice`` starts the run at low priority; agentprof itself never re-prioritizes anything."""
    return ["/usr/bin/nice", "-n", "10", python, "-m", "agentprof", "cleanup", "--auto",
            "--level", level]  # fmt: skip


def launch_auto(level: str) -> None:
    """Start ``agentprof cleanup --auto`` detached, at low priority, logging to logs/."""
    import sys

    log_dir = paths.logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    with open(log_dir / "cleanup.log", "ab") as log:
        subprocess.Popen(
            launch_argv(level, sys.executable),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
