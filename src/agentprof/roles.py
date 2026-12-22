"""Process roles: what a process is doing, whatever language it is written in.

agentprof reasons about roles (``test-run``, ``compile``, ``build-server`` …) rather than tool
names, so a Go, Rust or Java developer gets the same limits, alerts and reports as a Python one
(docs/plans/2026-12-21-process-roles.md). This module only classifies; nothing acts on roles
yet.

How a command line is read: the classifier finds the **program** and its **subcommand** as
separate words, never by searching the command line as text (a ``grep pytest`` is a search,
not a test run). It looks through wrapper programs (``env``, ``uv run``, ``npx``, ``bundle
exec`` …) and interpreters and hosts (``python -m pytest`` → ``pytest``, ``node
…/jest/bin/jest.js`` → ``jest``, ``dotnet …/VBCSCompiler.dll`` → ``vbcscompiler``, ``java
…GradleDaemon`` → ``gradledaemon``). Shells (``sh -c "…"``) are never classified by their
script text.

Rules come in packs per ecosystem; the first matching rule wins, user rules (``[[roles.rules]]``
in config.toml) first, then rules with a subcommand or argument condition before plain ones.
A process whose own role is ``other`` inherits the role of its nearest ancestor when that role
spreads to children (a test run's workers, a build's helpers).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

ROLES = (
    "agent",
    "test-run",
    "compile",
    "build",
    "build-server",
    "language-server",
    "install",
    "dev-server",
    "search",
    "container-vm",
    "system",
    "other",
)
# Roles whose children (workers, helpers) count as part of them.
INHERITED = frozenset({"test-run", "build", "install"})
MAX_INHERIT_DEPTH = 8

# Programs to look through to the real one.
_TRANSPARENT = frozenset({
    "env", "nice", "time", "nohup", "caffeinate", "exec", "command", "sudo", "timeout",
    "gtimeout", "flock", "sem", "stdbuf", "ionice", "taskpolicy", "xcrun", "arch",
    "uvx", "npx", "pnpx", "bunx", "corepack",
    "rtk",  # a command-rewriting proxy: `rtk git status`
})  # fmt: skip
# After these words a wrapper hands over to the program: `uv run pytest`, `bundle exec rspec`.
_WRAPPER_VERBS = {
    "uv": {"run", "tool"}, "poetry": {"run"}, "pipenv": {"run"}, "hatch": {"run"},
    "pdm": {"run"}, "rye": {"run"}, "pixi": {"run"}, "conda": {"run"}, "mamba": {"run"},
    "bundle": {"exec"}, "rtk": {"proxy"}, "agentprof": {"run"}, "pnpm": {"exec", "dlx"},
    "yarn": {"exec", "dlx"}, "npm": {"exec"},
}  # fmt: skip
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "fish", "ksh", "tcsh", "csh", "login"})
_PYTHON = re.compile(r"^python(\d+(\.\d+)*)?(-config)?$|^pypy\d*$")
_NODEISH = frozenset({"node", "nodejs", "bun", "deno", "tsx", "ts-node"})
_EXTENSIONS = (".exe", ".js", ".cjs", ".mjs", ".ts", ".dll", ".jar", ".py", ".pyz", ".sh", ".rb")
# A script named like this says nothing; use the package folder above it instead.
_GENERIC_SCRIPTS = frozenset({"cli", "index", "bin", "main", "run", "start", "server", "entry",
                              "launcher", "app", "program", "__main__"})  # fmt: skip
# dotnet exec / java options that take a value (skipped when looking for the program).
_VALUE_OPTS = frozenset({
    "--runtimeconfig", "--depsfile", "--additionalprobingpath", "--additional-deps", "--fx-version",
    "--roll-forward", "-cp", "-classpath", "--class-path", "-p", "--module-path", "-m", "-c",
    "-X", "-W",
})  # fmt: skip
_VERSIONED_AGENT = re.compile(r"/(claude|codex)/versions?/[^/]+$")


@dataclass(frozen=True)
class Rule:
    """``role`` for a ``program`` (normalized basename), optionally only with one of ``subs``
    as its first word, and with every word of ``args`` among its arguments (a word ending in
    ``*`` matches by prefix). ``paths`` matches by substring of the program's full path
    instead, for programs whose name says nothing (``…/pkg/tool/darwin_arm64/compile``)."""

    role: str
    ecosystem: str = ""
    programs: frozenset[str] = frozenset()
    subs: frozenset[str] = frozenset()
    args: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    suffixes: tuple[str, ...] = ()
    id: str = ""

    @property
    def specific(self) -> bool:
        return bool(self.subs or self.args)


@dataclass(frozen=True)
class Parsed:
    """A command line read as program, path, subcommand and arguments."""

    program: str  # normalized: lowercased basename, extension and version suffix removed
    path: str  # the token the program came from
    sub: str | None
    args: tuple[str, ...]
    via: tuple[str, ...] = ()  # wrappers and hosts looked through, for `explain`


@dataclass(frozen=True)
class Classification:
    role: str
    ecosystem: str
    program: str
    rule: str  # rule id, "inherited:<pid>", or "none"


@dataclass
class Classifier:
    rules: list[Rule] = field(default_factory=list)

    @classmethod
    def default(cls, user_rules: Iterable[Rule] = ()) -> Classifier:
        user = list(user_rules)
        packs = [r for pack in PACKS.values() for r in pack]
        ordered = (sorted(user, key=lambda r: not r.specific)
                   + sorted(packs, key=lambda r: not r.specific))  # fmt: skip
        return cls(ordered)

    def classify(self, argv: list[str] | None, name: str | None = None) -> Classification:
        parsed = parse(argv or ([name] if name else []), name)
        if parsed is None:
            return Classification("other", "", (name or "").lower(), "none")
        for rule in self.rules:
            if _matches(rule, parsed):
                return Classification(rule.role, rule.ecosystem, parsed.program, rule.id)
        return Classification("other", "", parsed.program, "none")

    def classify_tree(self, procs: dict[int, tuple[int, list[str] | None, str | None]]
                      ) -> dict[int, Classification]:  # fmt: skip
        """Roles for ``{pid: (ppid, argv, name)}``, with inheritance from ancestors."""
        own = {pid: self.classify(argv, name) for pid, (_, argv, name) in procs.items()}
        out: dict[int, Classification] = {}
        for pid, c in own.items():
            if c.role != "other":
                out[pid] = c
                continue
            ppid, depth, seen = procs[pid][0], 0, {pid}
            inherited = None
            while ppid in procs and ppid not in seen and depth < MAX_INHERIT_DEPTH:
                seen.add(ppid)
                anc = own[ppid]
                if anc.role in INHERITED:
                    inherited = Classification(anc.role, anc.ecosystem, c.program,
                                               f"inherited:{ppid}")  # fmt: skip
                    break
                if anc.role != "other":
                    break  # a classified ancestor of another kind: stop there
                ppid, depth = procs[ppid][0], depth + 1
            out[pid] = inherited or c
        return out


# ---------------------------------------------------------------------------- reading argv
def _norm(token: str) -> str:
    base = os.path.basename(token.rstrip("/")).lower()
    for ext in _EXTENSIONS:
        if base.endswith(ext) and len(base) > len(ext):
            base = base[: -len(ext)]
            break
    return base


def _script_name(path: str) -> str:
    """``…/node_modules/jest/bin/jest.js`` → ``jest``; ``…/vitest/vitest.mjs`` → ``vitest``;
    a generic ``cli.js`` or ``index.js`` takes its package folder's name."""
    name = _norm(path)
    if name in _GENERIC_SCRIPTS:
        parts = [
            p
            for p in path.split("/")
            if p and p not in ("bin", "dist", "lib", "build", "src", "out")
        ]
        if "node_modules" in path:
            after = path.split("node_modules/")[-1].split("/")
            pkg = "/".join(after[:2]) if after[0].startswith("@") else after[0]
            return _norm(pkg.split("/")[-1])
        if len(parts) >= 2:
            return _norm(parts[-2])
    return name


def _first_word(tokens: list[str], start: int) -> int | None:
    """Index of the first token from ``start`` that is not an option or an assignment."""
    i = start
    while i < len(tokens):
        t = tokens[i]
        if t.startswith(("-", "+")):  # options, and toolchain picks like `cargo +nightly`
            i += 2 if t in _VALUE_OPTS else 1
            continue
        if "=" in t and not t.startswith("/") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
            continue
        return i
    return None


def parse(argv: list[str], name: str | None = None) -> Parsed | None:
    """Find the program in a command line (see the module docstring); None when empty."""
    tokens = [t for t in argv if t is not None]
    via: list[str] = []
    i = _first_word(tokens, 0)
    while i is not None:
        raw = tokens[i]
        prog = _norm(raw)
        if prog in _SHELLS:
            return Parsed(prog, raw, None, tuple(tokens[i + 1 :]), tuple(via))
        verbs = _WRAPPER_VERBS.get(prog)
        if verbs is not None:
            j = _first_word(tokens, i + 1)
            if j is not None and tokens[j].lower() in verbs:
                via.append(f"{prog} {tokens[j].lower()}")
                i = _first_word(tokens, j + 1)
                continue
            if prog not in _TRANSPARENT:  # `npm test`, `bundle install`: the tool itself
                return _with_sub(prog, raw, tokens, i, via)
        if prog in _TRANSPARENT:
            via.append(prog)
            i = _first_word(tokens, i + 1)
            continue
        if _PYTHON.match(prog):
            via.append(prog)
            for j in range(i + 1, len(tokens) - 1):
                if tokens[j] == "-m":
                    mod = tokens[j + 1].split(".")[0].lower()
                    return _with_sub(mod.replace("_", "-") if mod != "py" else mod, tokens[j + 1],
                                     tokens, j + 1, via)  # fmt: skip
                if tokens[j] == "-c":
                    return Parsed(prog, raw, None, tuple(tokens[i + 1 :]), tuple(via))
            j = _first_word(tokens, i + 1)
            if j is None:
                return Parsed(prog, raw, None, (), tuple(via))
            return _with_sub(_script_name(tokens[j]), tokens[j], tokens, j, via)
        if prog in _NODEISH:
            via.append(prog)
            j = _first_word(tokens, i + 1)
            if j is None:
                return Parsed(prog, raw, None, (), tuple(via))
            if prog == "deno" and tokens[j] in ("run", "test", "task"):
                return _with_sub("deno", raw, tokens, i, via[:-1])
            return _with_sub(_script_name(tokens[j]), tokens[j], tokens, j, via)
        if prog == "dotnet":
            j = _first_word(tokens, i + 1)
            if j is not None and tokens[j] == "exec":
                j = _first_word(tokens, j + 1)
            if j is not None and tokens[j].lower().endswith(".dll"):
                via.append("dotnet")
                return _with_sub(_norm(tokens[j]), tokens[j], tokens, j, via)
            return _with_sub(prog, raw, tokens, i, via)
        if prog == "java":
            via.append("java")
            for j in range(i + 1, len(tokens)):
                t = tokens[j]
                if t == "-jar" and j + 1 < len(tokens):
                    return _with_sub(_norm(tokens[j + 1]), tokens[j + 1], tokens, j + 1, via)
            j = _first_word(tokens, i + 1)
            if j is not None:
                main = tokens[j]
                return _with_sub(main.split(".")[-1].lower(), main, tokens, j, via)
            return Parsed(prog, raw, None, (), tuple(via))
        return _with_sub(prog, raw, tokens, i, via)
    if name:
        return Parsed(_norm(name), name, None, (), ())
    return None


def _with_sub(prog: str, path: str, tokens: list[str], i: int, via: list[str]) -> Parsed:
    j = _first_word(tokens, i + 1)
    sub = tokens[j].lower() if j is not None else None
    return Parsed(prog, path, sub, tuple(t.lower() for t in tokens[i + 1 :]), tuple(via))


def _matches(rule: Rule, p: Parsed) -> bool:
    if rule.paths:
        if not any(s in p.path for s in rule.paths):
            return False
    elif rule.suffixes:
        if not any(p.program.endswith(s) for s in rule.suffixes):
            return False
    elif p.program not in rule.programs:
        return False
    if rule.subs and p.sub not in rule.subs:
        return False
    for want in rule.args:
        if want.endswith("*"):
            if not any(a.startswith(want[:-1]) for a in p.args):
                return False
        elif want not in p.args:
            return False
    return True


# ---------------------------------------------------------------------------- rule packs
def _r(role: str, eco: str, programs: str = "", subs: str = "", args: str = "",
       paths: tuple[str, ...] = (), suffixes: tuple[str, ...] = ()) -> Rule:  # fmt: skip
    progs = frozenset(programs.split()) if programs else frozenset()
    rid = f"{eco or 'any'}:{role}:{(programs or ','.join(paths) or ','.join(suffixes)).split()[0]}"
    if subs:
        rid += f" {subs.split()[0]}"
    return Rule(role, eco, progs, frozenset(subs.split()) if subs else frozenset(),
                tuple(args.split()) if args else (), paths, suffixes, rid)  # fmt: skip


PACKS: dict[str, list[Rule]] = {
    "agents": [
        _r("agent", "", "claude codex cursor-agent gemini aider opencode goose amp crush qwen"),
        _r("agent", "", paths=("/claude/versions/", "/.local/share/claude/", "/codex/versions/")),
    ],
    "python": [
        _r("test-run", "python", "pytest py.test unittest nose2 ward tox nox"),
        _r("install", "python", "pip pip3", "install download wheel"),
        _r("install", "python", "uv", "sync pip add lock"),
        _r("install", "python", "poetry", "install update add lock"),
        _r(
            "language-server",
            "python",
            "pyright-langserver pylsp jedi-language-server ruff-lsp basedpyright-langserver",
        ),
        _r("language-server", "python", paths=("pylance", "/ms-python.")),
        _r("dev-server", "python", "uvicorn gunicorn hypercorn daphne"),
        _r("dev-server", "python", "flask", "run"),
        _r("dev-server", "python", "manage", "runserver"),
        _r("test-run", "python", "manage", "test"),
        _r("compile", "python", "mypy dmypy"),
    ],
    "node": [
        _r("test-run", "node", "jest vitest mocha ava karma tap"),
        _r("test-run", "node", "playwright", "test"),
        _r("test-run", "node", "ng", "test e2e"),
        _r("test-run", "node", "npm pnpm yarn bun", "test t"),
        _r("test-run", "node", "npm pnpm yarn bun", "run", "test*"),
        _r("test-run", "node", "deno", "test"),
        _r("install", "node", "npm pnpm yarn bun", "install i ci add"),
        _r("compile", "node", "tsc esbuild swc"),
        _r("build", "node", "webpack rollup parcel"),
        _r("build", "node", "vite", "build"),
        _r("build", "node", "ng next nuxt", "build"),
        _r("build", "node", "turbo nx", "run build"),
        _r("dev-server", "node", "vite next nuxt", "dev serve start"),
        _r("dev-server", "node", "vite webpack-dev-server nodemon"),
        _r("dev-server", "node", "ng", "serve s"),
        _r("dev-server", "node", "npm pnpm yarn bun", "start dev"),
        _r("dev-server", "node", "npm pnpm yarn bun", "run", "dev"),
        _r("build", "node", "npm pnpm yarn bun", "run", "build"),
        _r(
            "language-server",
            "node",
            "tsserver typescript-language-server vtsls eslintserver vscode-eslint-language-server",
        ),
        _r("build-server", "node", paths=("/nx/src/daemon/", "/turbo/daemon")),
    ],
    "dotnet": [
        _r("test-run", "dotnet", "dotnet", "test vstest"),
        _r("test-run", "dotnet", "testhost vstest.console"),
        _r("build", "dotnet", "dotnet", "build publish pack msbuild"),
        _r("build-server", "dotnet", "msbuild", args="/nodemode:*"),
        _r("build", "dotnet", "msbuild"),
        _r("build-server", "dotnet", "vbcscompiler"),
        _r("compile", "dotnet", "csc vbc"),
        _r("install", "dotnet", "dotnet", "restore"),
        _r("dev-server", "dotnet", "dotnet", "run watch"),
        _r("language-server", "dotnet", "microsoft.codeanalysis.languageserver omnisharp"),
    ],
    "go": [
        _r("test-run", "go", "go", "test"),
        _r("build", "go", "go", "build install vet generate"),
        _r("install", "go", "go", "get"),
        _r("install", "go", "go", "mod", "download"),
        _r("dev-server", "go", "go", "run"),
        _r("dev-server", "go", "air"),
        _r("compile", "go", paths=("/pkg/tool/",)),
        _r("test-run", "go", suffixes=(".test",)),
        _r("language-server", "go", "gopls"),
    ],
    "rust": [
        _r("test-run", "rust", "cargo", "test nextest bench miri"),
        _r("test-run", "rust", "cargo-nextest"),
        _r("build", "rust", "cargo", "build check clippy doc"),
        _r("install", "rust", "cargo", "fetch install update"),
        _r("dev-server", "rust", "cargo", "run watch"),
        _r("compile", "rust", "rustc clippy-driver rustdoc"),
        _r("language-server", "rust", "rust-analyzer"),
        _r("build-server", "rust", "sccache"),
    ],
    "jvm": [
        _r("test-run", "jvm", "gradle gradlew", args="test"),
        _r("test-run", "jvm", "mvn mvnw", "test verify"),
        _r("build", "jvm", "gradle gradlew mvn mvnw ant sbt"),
        _r("build-server", "jvm", "gradledaemon kotlincompiledaemon"),
        _r("build-server", "jvm", paths=("devtools.build.lib.bazel", "/bazel/install/")),
        _r("build", "jvm", "bazel bazelisk"),
        _r("compile", "jvm", "javac kotlinc scalac"),
        _r("language-server", "jvm", "jdtls kotlin-language-server metals"),
        _r("language-server", "jvm", paths=("org.eclipse.equinox.launcher",)),
    ],
    "ruby": [
        _r("test-run", "ruby", "rspec minitest cucumber"),
        _r("test-run", "ruby", "rake rails", "test spec"),
        _r("install", "ruby", "bundle gem", "install update"),
        _r("dev-server", "ruby", "rails", "server s"),
        _r("dev-server", "ruby", "puma unicorn"),
        _r("language-server", "ruby", "ruby-lsp solargraph"),
    ],
    "native": [
        _r("test-run", "native", "ctest"),
        _r("test-run", "native", "make gmake", "test check"),
        _r("test-run", "native", "swift xcodebuild", "test"),
        _r("build", "native", "make gmake ninja xcodebuild"),
        _r("build", "native", "cmake", args="--build"),
        _r("build", "native", "swift", "build"),
        _r(
            "compile",
            "native",
            "clang clang++ cc c++ gcc g++ cc1 cc1plus cc1obj swiftc swift-frontend ld ld64 ld.lld lld ld-prime",
        ),
        _r("language-server", "native", "clangd sourcekit-lsp"),
    ],
    "php": [
        _r("test-run", "php", "phpunit pest"),
        _r("install", "php", "composer", "install update require"),
        _r("language-server", "php", "intelephense phpactor"),
    ],
    "elixir": [
        _r("test-run", "elixir", "mix", "test"),
        _r("build", "elixir", "mix", "compile"),
        _r("install", "elixir", "mix", "deps.get"),
        _r("dev-server", "elixir", "mix", "phx.server"),
        _r("language-server", "elixir", "elixir-ls lexical"),
    ],
    "tools": [
        _r("search", "", "grep ggrep egrep fgrep rg ag ack fd find mdfind locate"),
        _r("install", "", "brew", "install upgrade reinstall"),
        _r(
            "container-vm",
            "",
            "com.apple.virtualization.virtualmachine vfkit limactl colima orbstack orbstack-helper",
        ),
        _r("container-vm", "", paths=("qemu-system-",)),
        _r(
            "system",
            "",
            "fseventsd mds mds_stores mdworker mdworker_shared kernel_task windowserver",
        ),
    ],
}


def rule_from_dict(d: dict) -> Rule | None:
    """A user rule from config (``[[roles.rules]]``); None when it is not valid."""
    role = d.get("role")
    if role not in ROLES:
        return None

    def words(key: str) -> list[str]:
        v = d.get(key, [])
        if isinstance(v, str):
            v = v.split()
        return (
            [str(x).lower() for x in v if isinstance(x, (str, int))] if isinstance(v, list) else []
        )

    programs, paths = (
        words("programs"),
        [str(x) for x in (d.get("paths") or []) if isinstance(x, str)],
    )
    if not programs and not paths:
        return None
    eco = str(d.get("ecosystem") or "")
    return Rule(role, eco, frozenset(programs), frozenset(words("subs")), tuple(words("args")),
                tuple(paths), (), f"user:{role}:{(programs or paths)[0]}")  # fmt: skip


# ---------------------------------------------------------------------------- live processes
def classifier_from_config(cfg) -> Classifier:
    rules = [r for r in (rule_from_dict(d) for d in cfg.roles.rules) if r is not None]
    return Classifier.default(rules)


def scan(classifier: Classifier) -> list[dict]:
    """Every process this user can see, with its role. Memory is phys_footprint for the
    user's own processes and resident size for others (macOS hides others' footprint)."""
    import psutil

    from agentprof.sampler.footprint import phys_footprint

    uid = os.getuid()
    procs: dict[int, tuple[int, list[str] | None, str | None]] = {}
    mem: dict[int, int] = {}
    for p in psutil.process_iter(["pid", "ppid", "name", "cmdline", "uids", "memory_info"]):
        info = p.info
        try:
            own = bool(info["uids"]) and info["uids"].real == uid
        except (AttributeError, TypeError):
            own = False
        procs[info["pid"]] = (info["ppid"] or 0, info["cmdline"] or None, info["name"])
        fp = phys_footprint(info["pid"]) if own else None
        mi = info["memory_info"]
        mem[info["pid"]] = fp if fp else (mi.rss if mi else 0)
    # Other users' memory (root daemons) is hidden from psutil; /bin/ps is setuid and sees it.
    missing = [pid for pid, b in mem.items() if not b]
    if missing:
        import subprocess

        try:
            out = subprocess.run(["/bin/ps", "-axo", "pid=,rss="], capture_output=True,
                                 text=True, timeout=10).stdout  # fmt: skip
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    pid = int(parts[0])
                    if pid in mem and not mem[pid]:
                        mem[pid] = int(parts[1]) * 1024
        except (OSError, subprocess.SubprocessError):
            pass
    roles = classifier.classify_tree(procs)
    return [
        {"pid": pid, "ppid": procs[pid][0], "role": c.role, "ecosystem": c.ecosystem,
         "program": c.program, "rule": c.rule, "bytes": mem.get(pid, 0)}
        for pid, c in roles.items()
    ]  # fmt: skip


def summarize(rows: list[dict]) -> list[dict]:
    """Per role: process count, memory, ecosystems and the biggest programs."""
    by: dict[str, dict] = {}
    for r in rows:
        s = by.setdefault(r["role"], {"role": r["role"], "processes": 0, "bytes": 0,
                                      "ecosystems": {}, "programs": {}})  # fmt: skip
        s["processes"] += 1
        s["bytes"] += r["bytes"]
        if r["ecosystem"]:
            s["ecosystems"][r["ecosystem"]] = s["ecosystems"].get(r["ecosystem"], 0) + 1
        s["programs"][r["program"]] = s["programs"].get(r["program"], 0) + r["bytes"]
    order = {role: i for i, role in enumerate(ROLES)}
    return sorted(by.values(), key=lambda s: order.get(s["role"], 99))


def explain(classifier: Classifier, argv: list[str], name: str | None = None) -> dict:
    """How a command line is read and which rule decides its role (for `agentprof roles
    explain`)."""
    p = parse(argv, name)
    c = classifier.classify(argv, name)
    return {
        "argv": argv,
        "program": p.program if p else None,
        "path": p.path if p else None,
        "subcommand": p.sub if p else None,
        "looked_through": list(p.via) if p else [],
        "role": c.role,
        "ecosystem": c.ecosystem,
        "rule": c.rule,
    }
