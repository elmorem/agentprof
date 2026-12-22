"""Process roles: what a process is doing, whatever language it is written in.

agentprof reasons about roles (``test-run``, ``compile``, ``build-server`` …) rather than tool
names, so a Go, Rust or Java developer gets the same limits, alerts and reports as a Python one
(docs/plans/2026-12-21-process-roles.md). This module only classifies; nothing acts on roles
yet. ``ROLES`` and ``ECOSYSTEMS`` are a public contract (README, "Process roles").

How a command line is read (:func:`parse`): the classifier finds the **program** and its
**positional words** (the subcommand first), never by searching the command line as text, so
``grep pytest`` is a search and ``python app.py -m pytest`` runs ``app.py``.

* Wrappers are looked through, with their own options: ``timeout -s KILL 30 pytest``,
  ``nice -n 10 cargo test``, ``sudo -u x make``, ``env -u A B=1 pytest``, ``uv run --with x
  pytest``, ``npx --package jest jest``, ``bundle exec rspec``, ``xargs -n 1 rg``.
  ``command -v x`` is a lookup, not a run of ``x``.
* Interpreters and hosts are looked through: ``python -m pytest`` (only interpreter options
  before the script count), ``node -r x/register …/jest.js`` → ``jest``, ``node --test``,
  ``dotnet …/VBCSCompiler.dll`` → ``vbcscompiler``, ``java …GradleDaemon`` → ``gradledaemon``.
* A tool's own options with values are skipped when finding its subcommand (``pnpm -C dir
  test``, ``cargo --manifest-path x test``, ``make -C dir check``, ``xcodebuild -scheme X
  test``); everything after ``--`` is positional.
* Shells are never classified by their script text; :func:`classify_shell` (for guards, which
  see a shell string) splits a command into its simple commands and looks inside ``sh -c``.

Rules come in packs per ecosystem. User rules (``[[roles.rules]]`` in config.toml) are tried
first, then pack rules with more conditions before fewer. A process with no matching rule
inherits the role of its nearest ancestor when that role spreads to children (a test run's
workers, a build's helpers); a process that matched a rule, even as ``other``, keeps it.
"""

from __future__ import annotations

import os
import re
import shlex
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
# "" = not tied to one ecosystem (make, grep, a VM, an agent).
ECOSYSTEMS = (
    "python",
    "node",
    "dotnet",
    "go",
    "rust",
    "jvm",
    "ruby",
    "php",
    "elixir",
    "swift",
    "c",
    "",
)
INHERITED = frozenset({"test-run", "build", "install"})
MAX_INHERIT_DEPTH = 8

# Wrappers: options that take a value, and how many positional words come before the command.
_WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "env": (frozenset({"-u", "--unset", "-C", "--chdir", "-P", "-S"}), 0),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "time": (frozenset({"-o", "-f", "--format", "--output"}), 0),
    "timeout": (frozenset({"-s", "--signal", "-k", "--kill-after"}), 1),
    "gtimeout": (frozenset({"-s", "--signal", "-k", "--kill-after"}), 1),
    "sudo": (
        frozenset(
            {
                "-u",
                "-g",
                "-U",
                "-C",
                "-D",
                "-h",
                "-p",
                "-r",
                "-t",
                "--user",
                "--group",
                "--chdir",
                "--prompt",
            }
        ),
        0,
    ),
    "flock": (frozenset({"-w", "--timeout", "-E", "--conflict-exit-code"}), 1),
    "nohup": (frozenset(), 0),
    "caffeinate": (frozenset({"-t", "-w"}), 0),
    "exec": (frozenset({"-a"}), 0),
    "stdbuf": (frozenset({"-i", "-o", "-e"}), 0),
    "ionice": (frozenset({"-c", "-n", "-p"}), 0),
    "taskpolicy": (frozenset({"-c", "-d", "-g", "-p"}), 0),
    "xcrun": (frozenset({"--sdk", "--toolchain"}), 0),
    "arch": (frozenset(), 0),
    "xargs": (frozenset({"-n", "-L", "-P", "-I", "-s", "-E", "-d", "-a", "-J", "-R"}), 0),
    "uvx": (frozenset({"--from", "--with", "--python", "-p", "--with-requirements", "--index"}), 0),
    "npx": (frozenset({"--package", "-p", "--cache"}), 0),
    "pnpx": (frozenset({"--package", "-p"}), 0),
    "bunx": (frozenset({"--package", "-p"}), 0),
    "corepack": (frozenset(), 0),
    "rtk": (frozenset(), 0),  # a command-rewriting proxy: `rtk git status`
    "command": (frozenset(), 0),  # `command -v x` is a lookup: see parse()
}
# Programs that hand over to another after one of these verbs, with the verb's own options.
_RUNNERS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "uv": (
        frozenset({"run", "tool"}),
        frozenset(
            {
                "--with",
                "--from",
                "--python",
                "-p",
                "--directory",
                "--project",
                "--package",
                "--extra",
                "--group",
                "--env-file",
                "--index",
                "--with-requirements",
            }
        ),
    ),
    "poetry": (frozenset({"run"}), frozenset({"-C", "--directory", "-P", "--project"})),
    "pipenv": (frozenset({"run"}), frozenset()),
    "hatch": (frozenset({"run"}), frozenset({"-e", "--env"})),
    "pdm": (frozenset({"run"}), frozenset({"-p", "--project"})),
    "rye": (frozenset({"run"}), frozenset()),
    "pixi": (frozenset({"run"}), frozenset({"-e", "--environment", "--manifest-path"})),
    "conda": (frozenset({"run"}), frozenset({"-n", "--name", "-p", "--prefix"})),
    "mamba": (frozenset({"run"}), frozenset({"-n", "--name", "-p", "--prefix"})),
    "pipx": (frozenset({"run"}), frozenset({"--spec", "--python"})),
    "bundle": (frozenset({"exec"}), frozenset()),
    "rtk": (frozenset({"proxy"}), frozenset()),
    "agentprof": (frozenset({"run"}), frozenset({"--category", "--repo"})),
    "npm": (
        frozenset({"exec", "x"}),
        frozenset({"--package", "-p", "--prefix", "-w", "--workspace"}),
    ),
    "pnpm": (frozenset({"exec", "dlx"}), frozenset({"-C", "--dir", "--filter", "-F"})),
    "yarn": (frozenset({"exec", "dlx"}), frozenset({"--cwd"})),
    "bun": (frozenset({"x"}), frozenset({"--cwd"})),
}
# A tool's own options that take a value, skipped when finding its subcommand and words.
_TOOL_OPTS: dict[str, frozenset[str]] = {
    "npm": frozenset({"--prefix", "-w", "--workspace", "--loglevel"}),
    "pnpm": frozenset({"-C", "--dir", "--filter", "-F", "--reporter", "--loglevel"}),
    "yarn": frozenset({"--cwd"}),
    "bun": frozenset({"--cwd", "-c", "--config"}),
    "go": frozenset(
        {
            "-C",
            "-run",
            "-bench",
            "-count",
            "-timeout",
            "-p",
            "-tags",
            "-o",
            "-coverprofile",
            "-parallel",
            "-ldflags",
            "-gcflags",
        }
    ),
    "cargo": frozenset(
        {
            "--manifest-path",
            "-Z",
            "--config",
            "--color",
            "-C",
            "-p",
            "--package",
            "-j",
            "--jobs",
            "--target",
            "--features",
            "-F",
            "--profile",
            "--target-dir",
        }
    ),
    "mvn": frozenset(
        {
            "-pl",
            "--projects",
            "-T",
            "--threads",
            "-f",
            "--file",
            "-s",
            "--settings",
            "-P",
            "--activate-profiles",
            "-rf",
            "--resume-from",
        }
    ),
    "mvnw": frozenset({"-pl", "--projects", "-T", "--threads", "-f", "--file", "-s", "-P", "-rf"}),
    "gradle": frozenset(
        {
            "-x",
            "--exclude-task",
            "-p",
            "--project-dir",
            "-b",
            "--build-file",
            "-c",
            "--settings-file",
            "-I",
            "--init-script",
            "--console",
            "-g",
            "--gradle-user-home",
            "--max-workers",
        }
    ),
    "gradlew": frozenset(
        {
            "-x",
            "--exclude-task",
            "-p",
            "--project-dir",
            "-b",
            "-c",
            "-I",
            "--console",
            "-g",
            "--max-workers",
        }
    ),
    "make": frozenset(
        {"-C", "--directory", "-f", "--file", "--makefile", "-j", "--jobs", "-l", "-I", "-o", "-W"}
    ),
    "gmake": frozenset(
        {"-C", "--directory", "-f", "--file", "-j", "--jobs", "-l", "-I", "-o", "-W"}
    ),
    "xcodebuild": frozenset(
        {
            "-scheme",
            "-project",
            "-workspace",
            "-configuration",
            "-sdk",
            "-destination",
            "-derivedDataPath",
            "-target",
            "-arch",
            "-resultBundlePath",
            "-testPlan",
            "-only-testing",
            "-skip-testing",
        }
    ),
    "swift": frozenset({"--package-path", "-c", "--configuration", "--scratch-path", "--filter"}),
    "bazel": frozenset({"--bazelrc", "--output_base", "--output_user_root"}),
    "bazelisk": frozenset({"--bazelrc", "--output_base", "--output_user_root"}),
    "dotnet": frozenset(
        {
            "-c",
            "--configuration",
            "-f",
            "--framework",
            "-r",
            "--runtime",
            "-v",
            "--verbosity",
            "-o",
            "--output",
            "--project",
            "--filter",
            "-p",
            "--property",
        }
    ),
    "rails": frozenset({"-e", "--environment", "-p", "--port", "-b"}),
    "mix": frozenset(),
    "deno": frozenset({"--config", "-c", "--import-map"}),
}
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "fish", "ksh", "tcsh", "csh", "login"})
_PYTHON = re.compile(r"^python(\d+(\.\d+)*)?$|^pypy\d*$")
_PY_VALUE_OPTS = frozenset({"-W", "-X", "--check-hash-based-pycs"})
_NODEISH = frozenset({"node", "nodejs", "tsx", "ts-node"})
_NODE_VALUE_OPTS = frozenset(
    {
        "-r",
        "--require",
        "--import",
        "--loader",
        "--experimental-loader",
        "--env-file",
        "--inspect-port",
        "--title",
        "--conditions",
        "-C",
        "--max-old-space-size",
        "--stack-size",
    }
)
_BUN_SUBS = frozenset(
    {
        "test",
        "install",
        "i",
        "add",
        "remove",
        "run",
        "build",
        "x",
        "create",
        "upgrade",
        "pm",
        "link",
        "outdated",
    }
)
_DENO_SUBS = frozenset(
    {"run", "test", "task", "bench", "compile", "check", "fmt", "lint", "install", "serve", "cache"}
)
_JVM_VALUE_OPTS = frozenset(
    {
        "-cp",
        "-classpath",
        "--class-path",
        "-p",
        "--module-path",
        "--add-opens",
        "--add-exports",
        "--add-modules",
    }
)
_DOTNET_EXEC_OPTS = frozenset(
    {
        "--runtimeconfig",
        "--depsfile",
        "--additionalprobingpath",
        "--additional-deps",
        "--fx-version",
        "--roll-forward",
    }
)
_EXTENSIONS = (".exe", ".js", ".cjs", ".mjs", ".ts", ".dll", ".jar", ".py", ".pyz", ".sh", ".rb")
_GENERIC_SCRIPTS = frozenset(
    {
        "cli",
        "index",
        "bin",
        "main",
        "run",
        "start",
        "server",
        "entry",
        "launcher",
        "app",
        "program",
        "__main__",
        "test",
        "core",
    }
)
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass(frozen=True)
class Rule:
    """``role`` for a process whose program is one of ``programs`` (normalized; ``x*`` is a
    prefix) or whose program path contains one of ``paths`` or whose program ends with one
    of ``suffixes``; and, when given: its subcommand is one of ``subs``; the word after the
    subcommand matches one of ``arg1``; some positional word matches one of ``words``; every
    entry of ``args`` is among all its arguments. Patterns: ``x*`` prefix, ``*x`` suffix."""

    role: str
    ecosystem: str = ""
    programs: frozenset[str] = frozenset()
    subs: frozenset[str] = frozenset()
    arg1: frozenset[str] = frozenset()
    words: frozenset[str] = frozenset()
    args: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    suffixes: tuple[str, ...] = ()
    id: str = ""

    @property
    def weight(self) -> int:
        """More conditions first: `dotnet watch test` before `dotnet watch`."""
        return bool(self.subs) + bool(self.arg1) + bool(self.words) + len(self.args)


@dataclass(frozen=True)
class Parsed:
    """A command line read as program, path, positional words and all arguments."""

    program: str  # normalized: lowercased basename without extension
    path: str  # the token the program came from
    words: tuple[str, ...]  # positional words after the program (options and their values skipped)
    args: tuple[str, ...]  # every argument after the program, lowercased
    via: tuple[str, ...] = ()  # wrappers and hosts looked through, for `explain`

    @property
    def sub(self) -> str | None:
        return self.words[0] if self.words else None


@dataclass(frozen=True)
class Classification:
    role: str
    ecosystem: str
    program: str
    rule: str  # rule id; "inherited:<pid>"; or "none" (no rule matched)
    root: int | None = None  # the process the role came from (itself, or the ancestor)


# ---------------------------------------------------------------------------- reading argv
def _norm(token: str) -> str:
    base = os.path.basename(str(token).rstrip("/")).lower()
    for ext in _EXTENSIONS:
        if base.endswith(ext) and len(base) > len(ext):
            return base[: -len(ext)]
    return base


def _script_name(path: str) -> str:
    """``…/node_modules/jest/bin/jest.js`` → ``jest``; a generic ``cli.js`` takes its package's
    name (``@playwright/test/cli.js`` → ``playwright``: a scoped package with a generic name
    takes its scope)."""
    name = _norm(path)
    if name not in _GENERIC_SCRIPTS:
        return name
    if "node_modules/" in path:
        after = path.split("node_modules/")[-1].split("/")
        if after[0].startswith("@") and len(after) > 1:
            pkg = _norm(after[1])
            return _norm(after[0][1:]) if pkg in _GENERIC_SCRIPTS else pkg
        return _norm(after[0])
    parts = [
        p for p in path.split("/") if p and p not in ("bin", "dist", "lib", "build", "src", "out")
    ]
    return _norm(parts[-2]) if len(parts) >= 2 else name


def _positional(
    tokens: list[str], start: int, value_opts: frozenset[str] = frozenset()
) -> list[int]:
    """Indexes of positional words from ``start``: options (``-x``, ``--x``, ``+toolchain``)
    are skipped, with their value when they are in ``value_opts`` (``--x=y`` carries its own);
    ``NAME=value`` assignments before the first word are skipped; after ``--`` all are words."""
    out, i, seen_word = [], start, False
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            out.extend(range(i + 1, len(tokens)))
            break
        if t.startswith(("-", "+")) and t not in ("-", "+"):
            i += 2 if t in value_opts else 1
            continue
        if not seen_word and _ASSIGN.match(t):
            i += 1
            continue
        out.append(i)
        seen_word = True
        i += 1
    return out


def _first(tokens: list[str], start: int, value_opts: frozenset[str] = frozenset()) -> int | None:
    pos = _positional(tokens, start, value_opts)
    return pos[0] if pos else None


def _make(prog: str, path: str, tokens: list[str], i: int, via: list[str]) -> Parsed:
    opts = _TOOL_OPTS.get(prog, frozenset())
    words = tuple(tokens[j].lower() for j in _positional(tokens, i + 1, opts))
    return Parsed(prog, path, words, tuple(t.lower() for t in tokens[i + 1 :]), tuple(via))


def parse(argv: list | None, name: str | None = None) -> Parsed | None:
    """Find the program in a command line (see the module docstring); None when empty."""
    tokens = [t for t in (argv or []) if isinstance(t, str) and t]
    via: list[str] = []
    i = _first(tokens, 0)
    while i is not None:
        raw = tokens[i]
        prog = _norm(raw)
        if prog in _SHELLS:
            return Parsed(prog, raw, (), tuple(t.lower() for t in tokens[i + 1 :]), tuple(via))
        if prog == "command" and any(t in ("-v", "-V") for t in tokens[i + 1 : i + 3]):
            return _make(prog, raw, tokens, i, via)  # a lookup, not a run
        if prog in _RUNNERS:
            verbs, opts = _RUNNERS[prog]
            j = _first(tokens, i + 1, opts | _TOOL_OPTS.get(prog, frozenset()))
            if j is not None and tokens[j].lower() in verbs:
                via.append(f"{prog} {tokens[j].lower()}")
                i = _first(tokens, j + 1, opts)
                continue
            if prog not in _WRAPPERS:
                if prog == "bun":
                    return _bun(raw, tokens, i, via)
                return _make(prog, raw, tokens, i, via)
        if prog in _WRAPPERS:
            opts, skip = _WRAPPERS[prog]
            pos = _positional(tokens, i + 1, opts)
            if len(pos) <= skip:
                return _make(prog, raw, tokens, i, via)
            via.append(prog)
            i = pos[skip]
            continue
        if _PYTHON.match(prog):
            return _python(raw, prog, tokens, i, via)
        if prog in _NODEISH:
            return _node(raw, prog, tokens, i, via)
        if prog == "deno":
            j = _first(tokens, i + 1, _TOOL_OPTS["deno"])
            if j is not None and tokens[j].lower() not in _DENO_SUBS:
                via.append("deno")
                return _make(_script_name(tokens[j]), tokens[j], tokens, j, via)
            return _make(prog, raw, tokens, i, via)
        if prog == "bun":
            return _bun(raw, tokens, i, via)
        if prog == "dotnet":
            j = _first(tokens, i + 1)
            if j is not None and tokens[j] == "exec":
                j = _first(tokens, j + 1, _DOTNET_EXEC_OPTS)
            if j is not None and tokens[j].lower().endswith(".dll"):
                via.append("dotnet")
                return _make(_norm(tokens[j]), tokens[j], tokens, j, via)
            return _make(prog, raw, tokens, i, via)
        if prog == "java":
            via.append("java")
            k = i + 1
            while k < len(tokens):
                t = tokens[k]
                if t == "-jar" and k + 1 < len(tokens):
                    return _make(_norm(tokens[k + 1]), tokens[k + 1], tokens, k + 1, via)
                if t.startswith("-"):
                    k += 2 if t in _JVM_VALUE_OPTS else 1
                    continue
                return _make(t.split(".")[-1].lower(), t, tokens, k, via)  # the main class
            return Parsed(prog, raw, (), (), tuple(via))
        return _make(prog, raw, tokens, i, via)
    if name:
        return Parsed(_norm(name), name, (), (), ())
    return None


def _python(raw: str, prog: str, tokens: list[str], i: int, via: list[str]) -> Parsed:
    """Only interpreter options before the script count: `python app.py -m x` runs app.py."""
    via.append(prog)
    k = i + 1
    while k < len(tokens):
        t = tokens[k]
        if t == "-m" and k + 1 < len(tokens):
            mod = tokens[k + 1].lower()
            name = "pytest" if mod == "py.test" else mod.removesuffix(".__main__")
            return _make(name, tokens[k + 1], tokens, k + 1, via)
        if t == "-c":
            return Parsed(prog, raw, (), tuple(x.lower() for x in tokens[i + 1 :]), tuple(via))
        if t.startswith("-") and t != "-":
            k += 2 if t in _PY_VALUE_OPTS else 1
            continue
        return _make(_script_name(t), t, tokens, k, via)
    return Parsed(prog, raw, (), (), tuple(via))


def _node(raw: str, prog: str, tokens: list[str], i: int, via: list[str]) -> Parsed:
    via.append(prog)
    k = i + 1
    while k < len(tokens):
        t = tokens[k]
        if t in ("--test", "-e", "--eval", "-p", "--print"):  # node's own runner, or inline code
            return Parsed(prog, raw, (), tuple(x.lower() for x in tokens[i + 1 :]), tuple(via))
        if t.startswith("-"):
            k += 2 if t in _NODE_VALUE_OPTS else 1
            continue
        return _make(_script_name(t), t, tokens, k, via)
    return Parsed(prog, raw, (), (), tuple(via))


def _bun(raw: str, tokens: list[str], i: int, via: list[str]) -> Parsed:
    j = _first(tokens, i + 1, _TOOL_OPTS["bun"])
    if j is not None and tokens[j].lower() not in _BUN_SUBS:
        via.append("bun")
        return _make(_script_name(tokens[j]), tokens[j], tokens, j, via)
    return _make("bun", raw, tokens, i, via)


def _match(pattern: str, value: str | None) -> bool:
    if value is None:
        return False
    if pattern.endswith("*"):
        return value.startswith(pattern[:-1])
    if pattern.startswith("*"):
        return value.endswith(pattern[1:])
    return value == pattern


def _matches(rule: Rule, p: Parsed) -> bool:
    if rule.paths:
        if not any(s in p.path for s in rule.paths):
            return False
    elif rule.suffixes:
        if not any(p.program.endswith(s) for s in rule.suffixes):
            return False
    elif not any(_match(pat, p.program) for pat in rule.programs):
        return False
    if rule.subs and not any(_match(s, p.sub) for s in rule.subs):
        return False
    if rule.arg1:
        second = p.words[1] if len(p.words) > 1 else None
        if not any(_match(a, second) for a in rule.arg1):
            return False
    if rule.words and not any(_match(w, x) for w in rule.words for x in p.words[1:] or p.words):
        return False
    return all(any(_match(a, x) for x in p.args) for a in rule.args)


# ---------------------------------------------------------------------------- the classifier
@dataclass
class Classifier:
    rules: list[Rule] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Index rules by exact program; prefix, path and suffix rules are checked for all.
        self._by_program: dict[str, list[tuple[int, Rule]]] = {}
        self._general: list[tuple[int, Rule]] = []
        for n, r in enumerate(self.rules):
            exact = [p for p in r.programs if not p.endswith("*") and not p.startswith("*")]
            if r.paths or r.suffixes or len(exact) != len(r.programs):
                self._general.append((n, r))
            for p in exact:
                self._by_program.setdefault(p, []).append((n, r))

    @classmethod
    def default(cls, user_rules: Iterable[Rule] = ()) -> Classifier:
        packs = [r for pack in PACKS.values() for r in pack]
        return cls(
            sorted(user_rules, key=lambda r: -r.weight) + sorted(packs, key=lambda r: -r.weight)
        )

    def classify(self, argv: list | None, name: str | None = None) -> Classification:
        parsed = parse(argv, name)
        if parsed is None:
            return Classification("other", "", (name or "").lower(), "none")
        for _, rule in sorted(
            self._by_program.get(parsed.program, []) + self._general, key=lambda nr: nr[0]
        ):
            if _matches(rule, parsed):
                return Classification(rule.role, rule.ecosystem, parsed.program, rule.id)
        return Classification("other", "", parsed.program, "none")

    def classify_tree(
        self, procs: dict[int, tuple[int, list | None, str | None]]
    ) -> dict[int, Classification]:
        """Roles for ``{pid: (ppid, argv, name)}``; a process no rule matched inherits from its
        nearest ancestor whose role spreads (``INHERITED``)."""
        own = {pid: self.classify(argv, name) for pid, (_, argv, name) in procs.items()}
        out: dict[int, Classification] = {}
        for pid, c in own.items():
            if c.rule != "none":
                out[pid] = Classification(c.role, c.ecosystem, c.program, c.rule, pid)
                continue
            ppid, depth, seen, inherited = procs[pid][0], 0, {pid}, None
            while ppid in procs and ppid not in seen and depth < MAX_INHERIT_DEPTH:
                seen.add(ppid)
                anc = own[ppid]
                if anc.role in INHERITED:
                    inherited = Classification(
                        anc.role, anc.ecosystem, c.program, f"inherited:{ppid}", ppid
                    )
                    break
                if anc.rule != "none":
                    break  # a classified ancestor of another kind: stop there
                ppid, depth = procs[ppid][0], depth + 1
            out[pid] = inherited or Classification(c.role, c.ecosystem, c.program, c.rule, pid)
        return out


_SHELL_SPLIT = frozenset({"|", "||", "&&", ";", "&", "(", ")", "|&", ";;", "\n"})
_REDIRECT = re.compile(r"^\d*(>>?|<<?|&>|>&|<>)(&?\d+)?$")


def classify_shell(classifier: Classifier, command: str, depth: int = 0) -> list[Classification]:
    """The simple commands in a shell string (for guards, which see what an agent asks the
    shell to run), each classified, looking inside ``sh -c "…"``. A string that cannot be
    parsed gives ``[]``: a guard must then allow (fail open)."""
    text = command.replace("$(", " ( ").replace("`", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    out: list[Classification] = []
    seg: list[str] = []

    def flush() -> None:
        argv, skip = [], False
        for t in seg:
            if skip:
                skip = False
                continue
            if _REDIRECT.match(t) or t in (">", ">>", "<", "<<", "&>", ">&"):
                skip = not re.search(r"&\d+$", t)  # `2>&1` carries its target
                continue
            argv.append(t)
        seg.clear()
        if not argv:
            return
        p = parse(argv)
        if p and p.program in _SHELLS and depth < 3:
            for k, t in enumerate(argv):
                if t == "-c" and k + 1 < len(argv):
                    out.extend(classify_shell(classifier, argv[k + 1], depth + 1))
                    return
        out.append(classifier.classify(argv))

    for t in tokens:
        if t in _SHELL_SPLIT:
            flush()
        else:
            seg.append(t)
    flush()
    return out


# ---------------------------------------------------------------------------- rule packs
_IDS: set[str] = set()


def _r(
    role: str,
    eco: str,
    programs: str = "",
    subs: str = "",
    *,
    arg1: str = "",
    words: str = "",
    args: str = "",
    paths: tuple[str, ...] = (),
    suffixes: tuple[str, ...] = (),
    pack: str = "",
) -> Rule:
    """A pack rule. Its id is ``<pack>.<role>.<first program/path>[.<sub>]`` (numbered when
    two would collide); ids are stable as long as the rule is, and unique (tested)."""
    key = (programs.split() or [p.strip("/").replace("/", "_") for p in paths] or list(suffixes))[0]
    rid = f"{pack or eco or 'tools'}.{role}.{key}" + (f".{subs.split()[0]}" if subs else "")
    n, base = 2, rid
    while rid in _IDS:
        rid, n = f"{base}.{n}", n + 1
    _IDS.add(rid)

    def fs(s: str) -> frozenset[str]:
        return frozenset(s.split()) if s else frozenset()

    return Rule(
        role,
        eco,
        fs(programs),
        fs(subs),
        fs(arg1),
        fs(words),
        tuple(args.split()) if args else (),
        paths,
        suffixes,
        rid,
    )


PACKS: dict[str, list[Rule]] = {
    "agents": [
        _r(
            "agent",
            "",
            "claude claude-code codex cursor-agent gemini aider opencode goose amp crush qwen",
            pack="agents",
        ),
        _r(
            "agent",
            "",
            paths=("/claude/versions/", "/.local/share/claude/", "/codex/versions/"),
            pack="agents",
        ),
    ],
    "python": [
        _r("test-run", "python", "pytest py.test pytest-3 unittest nose2 ward tox nox"),
        _r("test-run", "python", "hatch", "test"),
        _r("test-run", "python", "manage", "test"),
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
        _r("compile", "python", "mypy dmypy"),
    ],
    "node": [
        _r("test-run", "node", "jest vitest mocha ava karma tap playwright"),
        _r("test-run", "node", "node", args="--test"),
        _r("test-run", "node", "ng", "test e2e"),
        _r("test-run", "node", "npm pnpm yarn bun", "test t"),
        _r("test-run", "node", "npm pnpm yarn bun", "run run-script", arg1="test*"),
        _r("test-run", "node", "yarn", "workspace", words="test*"),
        _r("test-run", "node", "deno", "test"),
        _r("install", "node", "npm pnpm yarn bun", "install i ci add"),
        _r("compile", "node", "tsc esbuild swc"),
        _r("build", "node", "webpack rollup parcel"),
        _r("build", "node", "vite ng next nuxt bun", "build"),
        _r("build", "node", "turbo nx", "run", arg1="build*"),
        _r("build", "node", "npm pnpm yarn bun", "run run-script", arg1="build*"),
        _r("dev-server", "node", "vite next nuxt", "dev serve start"),
        _r("dev-server", "node", "vite webpack-dev-server nodemon"),
        _r("dev-server", "node", "ng", "serve s"),
        _r("dev-server", "node", "npm pnpm yarn bun", "start dev"),
        _r("dev-server", "node", "npm pnpm yarn bun", "run run-script", arg1="dev* start* serve*"),
        _r(
            "language-server",
            "node",
            "tsserver typescript-language-server vtsls eslintserver vscode-eslint-language-server",
        ),
        _r("build-server", "node", paths=("/nx/src/daemon/", "/turbo/daemon")),
    ],
    "dotnet": [
        _r("test-run", "dotnet", "dotnet", "test vstest"),
        _r("test-run", "dotnet", "dotnet", "watch", words="test"),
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
        _r("install", "go", "go", "mod", arg1="download"),
        _r("dev-server", "go", "go", "run"),
        _r("dev-server", "go", "air"),
        _r("compile", "go", paths=("/pkg/tool/",)),
        _r("test-run", "go", suffixes=(".test",)),
        _r("language-server", "go", "gopls"),
    ],
    "rust": [
        _r("test-run", "rust", "cargo", "test t nextest bench miri"),
        _r("test-run", "rust", "cargo-nextest"),
        _r("build", "rust", "cargo", "build b check c clippy doc"),
        _r("install", "rust", "cargo", "fetch install update"),
        _r("dev-server", "rust", "cargo", "run r watch"),
        _r("compile", "rust", "rustc clippy-driver rustdoc"),
        _r("language-server", "rust", "rust-analyzer"),
        _r("build-server", "rust", "sccache"),
    ],
    "jvm": [
        _r("test-run", "jvm", "gradle gradlew", words="test *:test check *:check"),
        _r("test-run", "jvm", "mvn mvnw", words="test verify integration-test"),
        _r("build", "jvm", "gradle gradlew mvn mvnw ant sbt"),
        _r("build-server", "jvm", "gradledaemon kotlincompiledaemon"),
        _r("build-server", "jvm", paths=("devtools.build.lib.bazel", "/bazel/install/")),
        _r("test-run", "jvm", "bazel bazelisk", "test coverage"),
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
    "swift": [
        _r("test-run", "swift", "swift", "test"),
        _r("test-run", "swift", "xcodebuild", words="test test-without-building"),
        _r("build", "swift", "swift", "build"),
        _r("build", "swift", "xcodebuild"),
        _r("compile", "swift", "swiftc swift-frontend"),
        _r("language-server", "swift", "sourcekit-lsp"),
    ],
    "c": [
        _r("test-run", "c", "ctest"),
        _r("build", "c", "cmake", args="--build"),
        _r("build", "c", "ninja"),
        _r(
            "compile",
            "c",
            "clang clang++ cc c++ gcc g++ cc1 cc1plus cc1obj ld ld64 ld.lld lld ld-prime",
        ),
        _r("language-server", "c", "clangd"),
    ],
    "tools": [
        _r("test-run", "", "make gmake just task", "test check", pack="tools"),
        _r("build", "", "make gmake just task", pack="tools"),
        _r("search", "", "grep ggrep egrep fgrep rg ag ack fd find mdfind locate", pack="tools"),
        _r("install", "", "brew", "install upgrade reinstall", pack="tools"),
        _r(
            "container-vm",
            "",
            "com.apple.virtualization.virtualmachine com.apple.virtu* vfkit limactl colima orbstack "
            "orbstack-helper com.docker.virtualization com.docker.backend com.docker.hyperkit",
            pack="tools",
        ),
        _r("container-vm", "", paths=("qemu-system-",), pack="tools"),
        _r(
            "system",
            "",
            "fseventsd mds mds_stores mdworker mdworker_shared kernel_task windowserver",
            pack="tools",
        ),
    ],
}


# ---------------------------------------------------------------------------- user rules
_RULE_KEYS = frozenset(
    {"role", "ecosystem", "programs", "paths", "subs", "arg1", "words", "args", "id"}
)


def rule_problem(d: object) -> str | None:
    """Why a user rule (``[[roles.rules]]``) is not valid, or None."""
    if not isinstance(d, dict):
        return "a rule must be a table"
    unknown = sorted(set(d) - _RULE_KEYS)
    if unknown:
        return f"unknown key(s) {', '.join(unknown)}"
    if d.get("role") not in ROLES:
        return f"role must be one of {', '.join(ROLES)}"
    if d.get("ecosystem", "") not in ECOSYSTEMS:
        return f"ecosystem must be one of {', '.join(e for e in ECOSYSTEMS if e)} (or left out)"
    for key in ("programs", "paths", "subs", "arg1", "words", "args"):
        v = d.get(key)
        if v is None:
            continue
        items = [v] if isinstance(v, str) else v
        if not isinstance(items, list) or not all(isinstance(x, str) and x.strip() for x in items):
            return f"{key} must be a list of non-empty strings"
    if not d.get("programs") and not d.get("paths"):
        return "needs programs or paths"
    return None


def rule_from_dict(d: object) -> Rule | None:
    """A user rule from config; None when :func:`rule_problem` finds it invalid."""
    if rule_problem(d) is not None:
        return None
    assert isinstance(d, dict)

    def items(key: str) -> list[str]:
        v = d.get(key) or []
        return [v] if isinstance(v, str) else list(v)

    programs = [p if p.endswith("*") or p.startswith("*") else _norm(p) for p in items("programs")]
    paths = items("paths")
    rid = str(d.get("id") or f"user.{d['role']}.{(programs or paths)[0]}")
    return Rule(
        d["role"],
        d.get("ecosystem", ""),
        frozenset(programs),
        frozenset(s.lower() for s in items("subs")),
        frozenset(s.lower() for s in items("arg1")),
        frozenset(s.lower() for s in items("words")),
        tuple(s.lower() for s in items("args")),
        tuple(paths),
        (),
        rid,
    )


def config_problems(rules: list) -> list[str]:
    return [f"roles.rules[{n}]: {p}" for n, d in enumerate(rules) if (p := rule_problem(d))]


# ---------------------------------------------------------------------------- live processes
def classifier_from_config(cfg) -> Classifier:
    rules = [r for r in (rule_from_dict(d) for d in cfg.roles.rules) if r is not None]
    return Classifier.default(rules)


def scan(classifier: Classifier) -> list[dict]:
    """Every process this user can see, with its role. Memory is phys_footprint for the
    user's own processes and resident size for others (from /bin/ps, which is setuid)."""
    import subprocess

    import psutil

    from agentprof.sampler.footprint import phys_footprint

    uid = os.getuid()
    procs: dict[int, tuple[int, list | None, str | None]] = {}
    mem: dict[int, int] = {}
    for p in psutil.process_iter(["pid", "ppid", "name", "cmdline", "uids", "memory_info"]):
        info = p.info
        uids = info.get("uids")
        own = bool(uids) and getattr(uids, "real", None) == uid
        procs[info["pid"]] = (info["ppid"] or 0, info["cmdline"] or None, info["name"])
        fp = phys_footprint(info["pid"]) if own else None
        mi = info.get("memory_info")
        mem[info["pid"]] = fp or (mi.rss if mi else 0)
    if any(not b for b in mem.values()):
        try:
            out = subprocess.run(
                ["/bin/ps", "-axo", "pid=,rss="], capture_output=True, text=True, timeout=10
            ).stdout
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
        {
            "pid": pid,
            "ppid": procs[pid][0],
            "role": c.role,
            "ecosystem": c.ecosystem,
            "program": c.program,
            "rule": c.rule,
            "root": c.root,
            "bytes": mem.get(pid, 0),
        }
        for pid, c in roles.items()
    ]


def summarize(rows: list[dict]) -> list[dict]:
    """Per role: process count, groups (distinct roots), memory, ecosystems, biggest programs."""
    by: dict[str, dict] = {}
    for r in rows:
        s = by.setdefault(
            r["role"],
            {
                "role": r["role"],
                "processes": 0,
                "groups": set(),
                "bytes": 0,
                "ecosystems": {},
                "programs": {},
            },
        )
        s["processes"] += 1
        s["groups"].add(r.get("root"))
        s["bytes"] += r["bytes"]
        if r["ecosystem"]:
            s["ecosystems"][r["ecosystem"]] = s["ecosystems"].get(r["ecosystem"], 0) + 1
        s["programs"][r["program"]] = s["programs"].get(r["program"], 0) + r["bytes"]
    order = {role: i for i, role in enumerate(ROLES)}
    out = sorted(by.values(), key=lambda s: order.get(s["role"], 99))
    for s in out:
        s["groups"] = len(s["groups"])
    return out


def explain(classifier: Classifier, argv: list[str], name: str | None = None) -> dict:
    """How a command line is read and which rule decides its role."""
    p = parse(argv, name)
    c = classifier.classify(argv, name)
    return {
        "argv": argv,
        "program": p.program if p else None,
        "path": p.path if p else None,
        "subcommand": p.sub if p else None,
        "words": list(p.words) if p else [],
        "looked_through": list(p.via) if p else [],
        "role": c.role,
        "ecosystem": c.ecosystem,
        "rule": c.rule,
    }
