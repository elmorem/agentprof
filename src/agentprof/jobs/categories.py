"""argv -> normalized job category (spec §H.2).

Lightweight on purpose: imported by the job wrapper on every invocation.
"""

from __future__ import annotations

import os
import re

# Tool basename -> category. Values for multi-verb tools are resolved in categorize().
_SIMPLE = {
    "pytest": "pytest",
    "py.test": "pytest",
    "make": "make",
    "gmake": "make",
    "npm": "npm",
    "npx": "npm",
    "pnpm": "npm",
    "yarn": "npm",
    "docker-compose": "docker-compose",
    "tox": "tox",
    "nox": "tox",
    "cargo": "cargo",
    "go": "go",
    "just": "make",
    "task": "make",
    "msbuild": "dotnet-build",
}

# Wrapper programs to look through when finding the "real" tool.
_TRANSPARENT = {
    "env",
    "nice",
    "time",
    "nohup",
    "caffeinate",
    "exec",
    "command",
    "uv",
    "uvx",
    "poetry",
    "pipenv",
    "hatch",
    "pdm",
    "run",
    "sudo",
    "timeout",
    "gtimeout",
    "flock",
    "sem",
}

_PYTHON_RE = re.compile(r"^python(\d+(\.\d+)?)?$")
_SAFE_CATEGORY_RE = re.compile(r"[^a-z0-9_.-]+")

KNOWN_CATEGORIES = frozenset(
    set(_SIMPLE.values())
    | {
        "dotnet-build",
        "dotnet-test",
        "dotnet-other",
        "docker-compose",
        "docker",
        "python",
        "other",
    }
)


def sanitize_category(name: str) -> str:
    cleaned = _SAFE_CATEGORY_RE.sub("-", name.strip().lower()).strip("-")
    return cleaned[:40] or "other"


def _base(token: str) -> str:
    return os.path.basename(token).lower()


def categorize(argv: list[str], extra: dict[str, str] | None = None) -> str:
    """Return the normalized category for a command line.

    Scans past wrapper programs (``env``, ``uv run``, ``nice``, limiter scripts, ...) to
    the first token naming a known tool. Unknown -> ``other``.
    """
    extra = {k.lower(): v for k, v in (extra or {}).items()}
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        base = _base(tok)
        if not tok or tok.startswith("-") or ("=" in tok and not tok.startswith("/")):
            i += 1
            continue
        if base in extra:
            return sanitize_category(extra[base])
        if base in _SIMPLE:
            return _SIMPLE[base]
        if base == "dotnet":
            verb = _next_word(tokens, i + 1)
            if verb == "build":
                return "dotnet-build"
            if verb in ("test", "vstest"):
                return "dotnet-test"
            return "dotnet-other"
        if base == "docker":
            verb = _next_word(tokens, i + 1)
            if verb == "compose":
                return "docker-compose"
            return "docker"
        if _PYTHON_RE.match(base):
            # python -m pytest / python -m pip ...
            for j in range(i + 1, len(tokens) - 1):
                if tokens[j] == "-m":
                    mod = tokens[j + 1].split(".")[0].lower()
                    if mod in _SIMPLE:
                        return _SIMPLE[mod]
                    if mod in extra:
                        return sanitize_category(extra[mod])
                    return "python"
            return "python"
        if base in _TRANSPARENT:
            i += 1
            continue
        # Unknown program (often a limiter script): keep scanning its arguments, since
        # `runq pytest -x` should still be categorized as pytest.
        i += 1
    return "other"


def _next_word(tokens: list[str], start: int) -> str | None:
    for tok in tokens[start:]:
        if tok.startswith("-"):
            continue
        return tok.lower()
    return None
