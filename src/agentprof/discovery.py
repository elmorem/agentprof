"""``agentprof doctor``: read-only environment inventory (spec §F.1).

Read-only, local, no credentials, no source upload, no environment-variable values (names
only), no settings-file contents beyond hook commands (redacted). Every external command
runs with a timeout; missing tools are reported, never fatal.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import psutil

from agentprof import __version__, paths
from agentprof.config import Config
from agentprof.redact import redact_text

HOME = str(Path.home())

LIMITER_NAME_RE = re.compile(
    r"(limit|gate|queue|runq|withsem|semaphore|throttle|pytest|slot|mutex)", re.IGNORECASE
)
SCRIPT_KEYWORDS = {
    "flock": re.compile(r"\bflock\b"),
    "sem": re.compile(r"\bsem\b|semaphore", re.IGNORECASE),
    "gnu_parallel": re.compile(r"\bparallel\b"),
    "tmux": re.compile(r"\btmux\b"),
    "pytest": re.compile(r"pytest"),
    "xdist_n_flag": re.compile(r"(?:^|[\s\"'=\[,])(?:-n|--numprocesses)[\s=]", re.MULTILINE),
    "pgrep_or_ps_count": re.compile(r"\bpgrep\b|\bps\b.*\bpytest|\bwc -l\b"),
    "lockdir_mkdir": re.compile(r"mkdir\s+[^\n]*lock", re.IGNORECASE),
}
# NAME=<number> assignments that look like limits (reported as name/number only).
LIMIT_ASSIGN_RE = re.compile(
    r"\b([A-Za-z_]*(?:MAX|LIMIT|CONCURREN|SLOTS|PARALLEL|WORKERS|JOBS)[A-Za-z_]*)\s*[:=]\s*\"?(\d{1,4})\b",
    re.IGNORECASE,
)
XDIST_N_RE = re.compile(
    r"(?:^|[\s\"'=\[,])(?:-n|--numprocesses)[\s=]+(auto|logical|\d+)", re.MULTILINE
)
XDIST_MAX_RE = re.compile(r"--maxprocesses[\s=]+(\d+)")
ENV_NAME_RE = re.compile(r"PYTEST|XDIST|CLAUDE|AGENTPROF|DOCKER|COMPOSE|DOTNET|MSBUILD")
SKIP_DIRS = {
    "node_modules",
    ".venv",
    "venv",
    ".git",
    "__pycache__",
    ".tox",
    "bin",
    "obj",
    "dist",
    "build",
}


def tilde(p: str | Path) -> str:
    s = str(p)
    return "~" + s[len(HOME) :] if s.startswith(HOME) else s


def sh(cmd: list[str], timeout: float = 8.0) -> tuple[int | None, str]:
    """Run a read-only command; (returncode, stdout+stderr stripped). Never raises."""
    if shutil.which(cmd[0]) is None:
        return None, ""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return None, type(exc).__name__


def _first_line(s: str) -> str:
    return s.splitlines()[0].strip() if s else ""


# ---------------------------------------------------------------------------- sections
def hardware() -> dict:
    out = {}
    for key in (
        "hw.model",
        "machdep.cpu.brand_string",
        "hw.memsize",
        "hw.pagesize",
        "hw.physicalcpu",
        "hw.logicalcpu",
        "hw.perflevel0.physicalcpu",
        "hw.perflevel1.physicalcpu",
        "kern.osproductversion",
    ):
        rc, v = sh(["sysctl", "-n", key])
        out[key] = v if rc == 0 else None
    _, sw = sh(["sw_vers"])
    out["sw_vers"] = (
        dict(line.split(":", 1) for line in sw.splitlines() if ":" in line) if sw else None
    )
    if out["sw_vers"]:
        out["sw_vers"] = {k.strip(): v.strip() for k, v in out["sw_vers"].items()}
    out["uptime_h"] = round((time.time() - psutil.boot_time()) / 3600, 1)
    _, batt = sh(["pmset", "-g", "batt"])
    m = re.search(r"Now drawing from '([^']+)'", batt or "")
    out["power_source"] = m.group(1) if m else None
    out["process_count"] = len(psutil.pids())
    return out


def toolchain() -> dict:
    tools = {
        "python3": ["python3", "--version"],
        "uv": ["uv", "--version"],
        "poetry": ["poetry", "--version"],
        "pipenv": ["pipenv", "--version"],
        "pytest": ["pytest", "--version"],
        "dotnet": ["dotnet", "--list-sdks"],
        "docker": ["docker", "--version"],
        "docker_compose": ["docker", "compose", "version", "--short"],
        "claude": ["claude", "--version"],
        "git": ["git", "--version"],
    }
    out: dict = {"agentprof": __version__, "agentprof_python": sys.version.split()[0]}
    for name, cmd in tools.items():
        rc, v = sh(cmd, timeout=15)
        if rc is None:
            out[name] = None
        elif name == "dotnet":
            out[name] = (
                [ln.split(" [")[0] for ln in v.splitlines() if ln.strip()] if rc == 0 else None
            )
        else:
            out[name] = _first_line(v) if rc == 0 else f"error (rc={rc})"
    rc, v = sh(
        ["python3", "-c", "import importlib.metadata as m; print(m.version('pytest-xdist'))"]
    )
    out["pytest_xdist_in_python3"] = v if rc == 0 else None
    out["psutil"] = psutil.__version__
    return out


def _rc_files() -> list[Path]:
    h = Path.home()
    files = [
        h / n
        for n in (
            ".zshrc",
            ".zprofile",
            ".zshenv",
            ".zlogin",
            ".bashrc",
            ".bash_profile",
            ".profile",
        )
    ]
    for d in (h / ".oh-my-zsh" / "custom", h / ".zsh", h / ".config" / "zsh"):
        if d.is_dir():
            files += sorted(d.glob("*.zsh"))[:50]
    return [f for f in files if f.is_file()]


def _scan_rc(path: Path) -> list[dict]:
    """Lines mentioning pytest, with the enclosing function/alias name (never contents)."""
    hits = []
    func = None
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return hits
    fn_re = re.compile(r"^\s*(?:function\s+([\w:-]+)|([\w:-]+)\s*\(\)\s*)")
    alias_re = re.compile(r"^\s*alias\s+([\w:.-]+)=")
    for i, line in enumerate(lines, 1):
        m = fn_re.match(line)
        if m:
            func = m.group(1) or m.group(2)
        func_end = line.strip() == "}"
        if "pytest" in line:
            a = alias_re.match(line)
            hits.append(
                {
                    "file": tilde(path),
                    "line": i,
                    "defines": ("alias " + a.group(1))
                    if a
                    else (("function " + func) if func else None),
                }
            )
        if func_end:
            func = None
    return hits


def _script_flags(path: Path) -> dict | None:
    try:
        if path.stat().st_size > 256 * 1024:
            return None
        text = path.read_text(errors="strict")
    except (OSError, UnicodeDecodeError):
        return None  # binary
    flags = {k: bool(r.search(text)) for k, r in SCRIPT_KEYWORDS.items()}
    flags["limit_assignments"] = sorted({f"{n}={v}" for n, v in LIMIT_ASSIGN_RE.findall(text)})[:10]
    flags["xdist_n_values"] = sorted(set(XDIST_N_RE.findall(text)))
    return flags


def _hook_entries(settings_path: Path) -> list[dict]:
    try:
        data = json.loads(settings_path.read_text())
    except (OSError, ValueError):
        return []
    out = []
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return out
    for event, groups in hooks.items():
        for g in groups if isinstance(groups, list) else []:
            for h in (g.get("hooks") or []) if isinstance(g, dict) else []:
                cmd = h.get("command") if isinstance(h, dict) else None
                if not cmd:
                    continue
                entry = {
                    "settings": tilde(settings_path),
                    "event": event,
                    "matcher": g.get("matcher"),
                    "command": redact_text(cmd),
                }
                script = _referenced_script(cmd, settings_path)
                if script is not None:
                    entry["script"] = tilde(script)
                    entry["script_flags"] = _script_flags(script)
                out.append(entry)
    return out


def _referenced_script(cmd: str, settings_path: Path) -> Path | None:
    project_dir = settings_path.parent.parent
    for tok in re.split(r"\s+", cmd):
        tok = tok.strip("'\"")
        tok = tok.replace("$CLAUDE_PROJECT_DIR", str(project_dir)).replace(
            "${CLAUDE_PROJECT_DIR}", str(project_dir)
        )
        tok = os.path.expanduser(tok)
        if "/" in tok:
            p = Path(tok)
            if p.is_file():
                return p
    return None


def limiter(repos: list[Path]) -> dict:
    out: dict = {
        "rc_pytest_mentions": [],
        "path_scripts": [],
        "lock_files": [],
        "claude_hooks": [],
        "pytest_hooks": [],
    }
    for f in _rc_files():
        out["rc_pytest_mentions"] += _scan_rc(f)
    seen: set[str] = set()
    for d in os.environ.get("PATH", "").split(os.pathsep):
        dp = Path(d)
        if (
            not dp.is_dir()
            or str(dp) in seen
            or str(dp).startswith(("/usr/bin", "/bin", "/sbin", "/usr/sbin", "/System"))
        ):
            continue
        seen.add(str(dp))
        try:
            entries = list(dp.iterdir())
        except OSError:
            continue
        for e in entries:
            if LIMITER_NAME_RE.search(e.name) and e.is_file() and os.access(e, os.X_OK):
                out["path_scripts"].append({"path": tilde(e), "flags": _script_flags(e)})
    for d in (
        Path("/tmp"),
        Path("/private/tmp"),
        Path.home() / "Library" / "Caches",
        Path(os.environ.get("TMPDIR", "/tmp")),
    ):
        try:
            for e in d.iterdir():
                if re.search(
                    r"(pytest|limit|sem|slot|gate|queue).*(lock|sem|slot)|\.lock$",
                    e.name,
                    re.IGNORECASE,
                ) and LIMITER_NAME_RE.search(e.name):
                    out["lock_files"].append(tilde(e))
        except OSError:
            continue
    out["lock_files"] = sorted(set(out["lock_files"]))[:50]
    settings_files = [
        Path.home() / ".claude" / "settings.json",
        Path.home() / ".claude" / "settings.local.json",
    ]
    for r in repos:
        settings_files += [r / ".claude" / "settings.json", r / ".claude" / "settings.local.json"]
    for s in settings_files:
        if s.is_file():
            out["claude_hooks"] += _hook_entries(s)
    out["pytest_hooks"] = [
        h
        for h in out["claude_hooks"]
        if "pytest" in (h.get("command") or "").lower()
        or (h.get("script_flags") or {}).get("pytest")
    ]
    return out


def find_repos(roots: list[str], max_repos: int) -> list[Path]:
    repos: list[Path] = []

    def walk(d: Path, depth: int) -> None:
        if len(repos) >= max_repos or depth > 3:
            return
        try:
            if (d / ".git").exists():
                repos.append(d)
                return
            for child in sorted(d.iterdir()):
                if (
                    child.is_dir()
                    and not child.name.startswith(".")
                    and child.name not in SKIP_DIRS
                ):
                    walk(child, depth + 1)
        except OSError:
            return

    for r in roots:
        p = Path(os.path.expanduser(r))
        if p.is_dir():
            walk(p, 0)
    return repos


def _compose_services(path: Path) -> list[str]:
    services, in_services = [], False
    try:
        for line in path.read_text(errors="replace").splitlines():
            if re.match(r"^services:\s*$", line):
                in_services = True
                continue
            if in_services:
                if re.match(r"^\S", line):
                    break
                m = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
                if m:
                    services.append(m.group(1))
    except OSError:
        pass
    return services


def _pytest_config(repo: Path) -> dict:
    found: dict = {}
    for name in (
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "tox.ini",
        "Makefile",
        "justfile",
        "Taskfile.yml",
    ):
        p = repo / name
        if not p.is_file():
            continue
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        if "pytest" not in text and name not in ("pytest.ini",):
            continue
        n_vals = sorted(set(XDIST_N_RE.findall(text)))
        mx = sorted(set(XDIST_MAX_RE.findall(text)))
        lines = [i for i, ln in enumerate(text.splitlines(), 1) if "pytest" in ln][:10]
        found[name] = {"pytest_lines": lines, "xdist_n": n_vals, "maxprocesses": mx}
    return found


def projects(repos: list[Path]) -> dict:
    out = {"repo_count": len(repos), "repos": []}
    for r in repos:
        rc, wt = sh(["git", "-C", str(r), "worktree", "list", "--porcelain"], timeout=5)
        n_wt = (
            wt.count("\nworktree ") + (1 if wt.startswith("worktree ") else 0) if rc == 0 else None
        )
        env = [
            n
            for n, f in (
                ("uv", "uv.lock"),
                ("poetry", "poetry.lock"),
                ("pipenv", "Pipfile"),
                ("venv", ".venv"),
                ("requirements", "requirements.txt"),
            )
            if (r / f).exists()
        ]
        dotnet = (
            len(list(r.glob("*.sln")))
            + len(list(r.glob("*/*.csproj")))
            + len(list(r.glob("*.csproj")))
        )
        compose = {}
        for pat in (
            "docker-compose*.yml",
            "docker-compose*.yaml",
            "compose*.yml",
            "compose*.yaml",
            "*/docker-compose*.yml",
        ):
            for c in r.glob(pat):
                compose[str(c.relative_to(r))] = _compose_services(c)
        out["repos"].append(
            {
                "name": r.name,
                "path": tilde(r),
                "worktrees": n_wt,
                "python_env": env,
                "dotnet_projects": dotnet,
                "compose": compose,
                "pytest_config": _pytest_config(r),
            }
        )
    return out


def _docker_settings() -> dict:
    keys = re.compile(
        r"(?i)(resourcesaver|autopause|virtualization|vmm|memorymib|cpus|swapmib|disksize|useContainerd|useRosetta)"
    )
    out = {}
    base = Path.home() / "Library" / "Group Containers" / "group.com.docker"
    for name in ("settings-store.json", "settings.json"):
        p = base / name
        if p.is_file():
            try:
                data = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            for k, v in data.items():
                if keys.search(k) and isinstance(v, (bool, int, float, str)) and len(str(v)) < 40:
                    out[k] = v
            out["_file"] = tilde(p)
            break
    return out


def docker() -> dict:
    out: dict = {"cli": shutil.which("docker") is not None}
    if not out["cli"]:
        return out
    rc, ctx = sh(["docker", "context", "show"])
    out["context"] = ctx if rc == 0 else None
    rc, info = sh(["docker", "system", "info", "--format", "{{json .}}"], timeout=20)
    if rc == 0 and info.startswith("{"):
        try:
            d = json.loads(info)
            out["info"] = {
                k: d.get(k)
                for k in (
                    "OperatingSystem",
                    "ServerVersion",
                    "NCPU",
                    "MemTotal",
                    "Name",
                    "KernelVersion",
                    "Driver",
                    "Architecture",
                )
            }
            os_name = (d.get("OperatingSystem") or "").lower()
            out["runtime"] = (
                "Docker Desktop"
                if "docker desktop" in os_name
                else "OrbStack"
                if "orbstack" in os_name
                else "Colima"
                if "colima" in (out.get("context") or "").lower()
                else d.get("OperatingSystem")
            )
        except ValueError:
            out["info"] = None
    else:
        out["info"] = None
        out["daemon"] = "not reachable (stopped, paused by Resource Saver, or absent)"
    rc, ps = sh(["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"], timeout=15)
    out["running_containers"] = (
        [
            {
                "name": ln.split("\t")[0],
                "image": ln.split("\t")[1].split("@")[0] if "\t" in ln else None,
            }
            for ln in ps.splitlines()
        ]
        if rc == 0 and ps
        else []
    )
    rc, cls = sh(["docker", "compose", "ls", "--format", "json"], timeout=15)
    try:
        out["compose_projects"] = (
            [p.get("Name") for p in json.loads(cls)] if rc == 0 and cls else []
        )
    except ValueError:
        out["compose_projects"] = []
    socks = []
    from agentprof.sampler.docker import candidate_sockets

    for s in candidate_sockets():
        p = Path(s)
        if p.exists():
            try:
                st = p.stat()
                socks.append({"path": tilde(p), "owned_by_me": st.st_uid == os.getuid()})
            except OSError:
                socks.append({"path": tilde(p), "owned_by_me": None})
    out["sockets"] = socks
    out["desktop_settings"] = _docker_settings()
    return out


def memory_events(limit: int = 30, dirs: list[Path] | None = None) -> list[dict]:
    """macOS diagnostic reports that indicate memory emergencies or hangs (newest first).

    Jetsam reports are summarised as reason counts plus the largest process name; no other
    report content is read."""
    out = []
    dirs = dirs or [
        Path("/Library/Logs/DiagnosticReports"),
        Path.home() / "Library" / "Logs" / "DiagnosticReports",
    ]
    pat = re.compile(
        r"(JetsamEvent|\.hang$|\.panic$|ResetCounter|WindowServer.*\.(?:ips|spin)|stacks-)",
        re.IGNORECASE,
    )
    files = []
    for d in dirs:
        try:
            files += [f for f in d.iterdir() if pat.search(f.name)]
        except OSError:
            continue
    for f in sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)[:limit]:
        e = {
            "file": f.name,
            "time": time.strftime("%Y-%m-%d %H:%M", time.localtime(f.stat().st_mtime)),
        }
        if f.name.startswith("JetsamEvent"):
            try:
                body = json.loads(f.read_text().split("\n", 1)[1])
                reasons: dict[str, int] = {}
                for proc in body.get("processes", []):
                    if proc.get("reason"):
                        reasons[proc["reason"]] = reasons.get(proc["reason"], 0) + 1
                ms = body.get("memoryStatus", {})
                free = (ms.get("memoryPages") or {}).get("free")
                e.update(
                    largest_process=body.get("largestProcess"),
                    kill_reasons=reasons,
                    free_mb=round(free * ms.get("pageSize", 16384) / 2**20)
                    if free is not None
                    else None,
                )
            except (OSError, ValueError, IndexError):
                e["unreadable"] = True
        out.append(e)
    return out


def environment() -> dict:
    names = sorted(n for n in os.environ if ENV_NAME_RE.search(n))
    return {
        "relevant_env_var_names": names,
        "claude_code_session_id_present": "CLAUDE_CODE_SESSION_ID" in os.environ,
        "agentprof_home": tilde(paths.home()),
        "agentprof_on_path": tilde(shutil.which("agentprof"))
        if shutil.which("agentprof")
        else None,
        "collector_plist_installed": paths.plist_path().exists(),
    }


def open_questions(report: dict) -> list[str]:
    q = []
    lim = report["limiter"]
    if lim["pytest_hooks"]:
        names = ", ".join(
            sorted({h.get("script") or h["command"][:60] for h in lim["pytest_hooks"]})
        )
        q.append(
            f"A Claude Code hook mentions pytest ({names}). Is this the 'six' limiter? "
            "Does the limit of six count pytest invocations, xdist workers, or both?"
        )
    elif lim["path_scripts"] or lim["rc_pytest_mentions"]:
        q.append(
            "Possible limiter candidates were found (see 'pytest limiter'). Which one enforces the limit of six, "
            "and does it count pytest invocations, xdist workers, or both?"
        )
    else:
        q.append(
            "No limiter implementation was found. Where is the limit of six implemented, and does it count "
            "pytest invocations, xdist workers, or both?"
        )
    xdist = sorted(
        {
            v
            for r in report["projects"]["repos"]
            for f in r["pytest_config"].values()
            for v in f["xdist_n"]
        }
    )
    if xdist:
        q.append(
            f"pytest-xdist `-n` values seen in repo configs: {', '.join(xdist)}. Effective parallelism may be 6 × workers — confirm which -n agents use."
        )
    else:
        q.append(
            "No pytest-xdist `-n` setting found in repo configs. Do agents pass `-n` on the command line?"
        )
    d = report["docker"]
    if not d.get("cli"):
        q.append(
            "Docker CLI not found on PATH. Which Docker runtime is in use (Docker Desktop, OrbStack, Colima)?"
        )
    elif not d.get("info"):
        q.append(
            "The Docker daemon did not answer. Is Docker normally running during agent work, and is Resource Saver enabled?"
        )
    if not report["environment"]["claude_code_session_id_present"]:
        q.append(
            "CLAUDE_CODE_SESSION_ID was not present in doctor's environment (expected when run outside Claude Code). Verify it reaches wrapped commands by running doctor from a Claude Code Bash tool."
        )
    q.append(
        "Has running more than six concurrent pytest jobs produced a concrete symptom (swap thrash, Docker VM OOM, timeouts, UI freezes)?"
    )
    return q


def inventory(cfg: Config) -> dict:
    repos = find_repos(cfg.discovery.dev_roots, cfg.discovery.max_repos)
    report = {
        "generated_by": f"agentprof {__version__}",
        "dev_roots_scanned": [
            tilde(os.path.expanduser(r))
            for r in cfg.discovery.dev_roots
            if os.path.isdir(os.path.expanduser(r))
        ],
        "hardware": hardware(),
        "toolchain": toolchain(),
        "limiter": limiter(repos),
        "projects": projects(repos),
        "docker": docker(),
        "memory_events": memory_events(),
        "environment": environment(),
    }
    report["open_questions"] = open_questions(report)
    return report


# ---------------------------------------------------------------------------- rendering
def render_text(r: dict) -> str:
    hw, tc, lim, pj, dk, env = (
        r[k] for k in ("hardware", "toolchain", "limiter", "projects", "docker", "environment")
    )
    mem = int(hw.get("hw.memsize") or 0)
    lines = [
        f"agentprof doctor ({r['generated_by']}) — read-only inventory",
        "",
        "Hardware / OS",
        f"  model {hw.get('hw.model')} · {hw.get('machdep.cpu.brand_string')} · {mem / 1024**3:.0f} GiB · "
        f"{hw.get('hw.physicalcpu')} physical / {hw.get('hw.logicalcpu')} logical CPUs "
        f"(P {hw.get('hw.perflevel0.physicalcpu')}, E {hw.get('hw.perflevel1.physicalcpu')})",
        f"  macOS {hw.get('kern.osproductversion')} · page size {hw.get('hw.pagesize')} · uptime {hw.get('uptime_h')} h · "
        f"power {hw.get('power_source')} · {hw.get('process_count')} processes",
        "",
        "Toolchain",
    ]
    for k, v in tc.items():
        lines.append(f"  {k}: {v if v is not None else 'not found'}")
    lines += ["", "pytest limiter (the critical question)"]
    if lim["pytest_hooks"]:
        lines.append("  Claude Code hooks mentioning pytest:")
        for h in lim["pytest_hooks"]:
            lines.append(
                f"    [{h['event']} matcher={h.get('matcher')}] {h['command']}  ({h['settings']})"
            )
            if h.get("script_flags"):
                f = h["script_flags"]
                on = [k for k, v in f.items() if v is True]
                lines.append(
                    f"      script {h.get('script')}: uses {', '.join(on) or 'none of the known mechanisms'}"
                )
                if f.get("limit_assignments"):
                    lines.append(
                        f"      limit-like assignments: {', '.join(f['limit_assignments'])}"
                    )
                if f.get("xdist_n_values"):
                    lines.append(f"      xdist -n values: {', '.join(f['xdist_n_values'])}")
    other_hooks = [h for h in lim["claude_hooks"] if h not in lim["pytest_hooks"]]
    if other_hooks:
        lines.append(
            f"  Other Claude Code hooks: {len(other_hooks)} (events: {', '.join(sorted({h['event'] for h in other_hooks}))})"
        )
    for m in lim["rc_pytest_mentions"]:
        lines.append(
            f"  rc file mentions pytest: {m['file']}:{m['line']} {('(' + m['defines'] + ')') if m['defines'] else ''}"
        )
    for s in lim["path_scripts"]:
        f = s["flags"] or {}
        on = [k for k, v in f.items() if v is True]
        lines.append(f"  PATH script {s['path']}: {', '.join(on) or 'binary/none'}")
    if lim["lock_files"]:
        lines.append(f"  lock/semaphore-like files: {', '.join(lim['lock_files'][:10])}")
    if not (lim["pytest_hooks"] or lim["rc_pytest_mentions"] or lim["path_scripts"]):
        lines.append("  nothing found")
    lines += [
        "",
        f"Projects ({pj['repo_count']} git repos under {', '.join(r['dev_roots_scanned']) or 'no dev roots'})",
    ]
    for repo in pj["repos"][:40]:
        bits = [f"worktrees={repo['worktrees']}"]
        if repo["python_env"]:
            bits.append("env=" + "+".join(repo["python_env"]))
        if repo["dotnet_projects"]:
            bits.append(f"dotnet={repo['dotnet_projects']}")
        if repo["compose"]:
            bits.append(
                "compose=" + "; ".join(f"{k}: {','.join(v)}" for k, v in repo["compose"].items())
            )
        xd = sorted({v for f in repo["pytest_config"].values() for v in f["xdist_n"]})
        if xd:
            bits.append("xdist -n " + ",".join(xd))
        lines.append(f"  {repo['name']}: {' · '.join(bits)}")
    if len(pj["repos"]) > 40:
        lines.append(f"  … {len(pj['repos']) - 40} more (see --json)")
    lines += ["", "Docker"]
    if not dk.get("cli"):
        lines.append("  docker CLI not found")
    else:
        lines.append(f"  runtime: {dk.get('runtime') or 'unknown'} · context {dk.get('context')}")
        if dk.get("info"):
            i = dk["info"]
            lines.append(
                f"  engine {i.get('ServerVersion')} · VM {i.get('NCPU')} CPUs / {int(i.get('MemTotal') or 0) / 1024**3:.1f} GiB · {i.get('OperatingSystem')}"
            )
        else:
            lines.append(f"  daemon: {dk.get('daemon')}")
        lines.append(
            f"  running containers: {len(dk.get('running_containers') or [])} · compose projects: {', '.join(dk.get('compose_projects') or []) or 'none'}"
        )
        for s in dk.get("sockets") or []:
            lines.append(f"  socket {s['path']} (owned by me: {s['owned_by_me']})")
        if dk.get("desktop_settings"):
            lines.append(
                "  Docker Desktop settings: "
                + ", ".join(
                    f"{k}={v}" for k, v in dk["desktop_settings"].items() if not k.startswith("_")
                )
            )
    lines += ["", "Memory emergencies / hangs (macOS diagnostic reports, newest first)"]
    for e in r.get("memory_events") or []:
        extra = ""
        if "kill_reasons" in e:
            extra = (
                f" · killed: {', '.join(f'{k} {v}' for k, v in e['kill_reasons'].items()) or 'none'}"
                f" · free {e.get('free_mb')} MB · largest {e.get('largest_process')}"
            )
        lines.append(f"  {e['time']}  {e['file']}{extra}")
    if not r.get("memory_events"):
        lines.append("  none found")
    lines += [
        "",
        "Environment (names only, never values)",
        f"  relevant variable names: {', '.join(env['relevant_env_var_names']) or 'none'}",
        f"  CLAUDE_CODE_SESSION_ID present: {env['claude_code_session_id_present']}",
        f"  agentprof home: {env['agentprof_home']} · on PATH: {env['agentprof_on_path']} · LaunchAgent installed: {env['collector_plist_installed']}",
        "",
        "Open questions for Mark",
    ]
    lines += [f"  {i}. {q}" for i, q in enumerate(r["open_questions"], 1)]
    return "\n".join(lines) + "\n"
