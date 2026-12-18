"""Settings: list, change and check the values in config.toml, and share the guards' limits.

Every threshold agentprof uses is a setting in ``config.toml`` with a default in
:mod:`agentprof.config`. This module gives them dotted names (``disk.warn_gb``), lists them with
their defaults and the comment from the default file, changes one value in place (keeping the
rest of the file and its comments, with a dated backup), and reports values that are invalid and
therefore replaced by their defaults.

It also writes ``guards.env``: the limits of the guards that live outside agentprof (pytest-guard,
build-guard, memcap, grep-guard) as plain ``KEY=value`` lines, which those scripts read instead
of TOML.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import tomllib
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path

from agentprof import config, paths

BACKUP_PREFIX = "config.toml.settings-bak-"
BACKUPS_KEPT = 20
# Sections the running collector applies without a restart; the rest take effect at its next start.
LIVE_SECTIONS = frozenset({"guards", "limiter"})
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


class SettingsError(ValueError):
    """A setting could not be changed; the file was left as it was."""


@dataclass(frozen=True)
class Setting:
    key: str  # dotted: "disk.warn_gb", "collect.interesting.min_rss_mb"
    default: object
    help: str

    @property
    def section(self) -> str:
        return self.key.rsplit(".", 1)[0]

    @property
    def leaf(self) -> str:
        return self.key.rsplit(".", 1)[1]

    @property
    def live(self) -> bool:
        return self.key.split(".", 1)[0] in LIVE_SECTIONS


# ---------------------------------------------------------------------------- registry
def _default_comments() -> dict[str, str]:
    """``section.key`` -> its inline comment in :data:`config.DEFAULT_TOML`."""
    out: dict[str, str] = {}
    section = ""
    for raw in config.DEFAULT_TOML.splitlines():
        line = raw.strip()
        m = re.match(r"^\[([A-Za-z0-9_.-]+)\]", line)
        if m:
            section = m.group(1)
            continue
        m = re.match(r"^([A-Za-z0-9_-]+)\s*=", line)
        if m and section:
            _, comment = _split_comment(line[m.end() :])
            if comment:
                out[f"{section}.{m.group(1)}"] = comment.lstrip("#").strip()
    return out


def registry() -> dict[str, Setting]:
    """Every setting, by dotted key, in file order."""
    comments = _default_comments()
    out: dict[str, Setting] = {}

    def walk(obj, prefix: str) -> None:
        for f in fields(obj):
            value = getattr(obj, f.name)
            key = f"{prefix}.{f.name}"
            if is_dataclass(value):
                walk(value, key)
            else:
                out[key] = Setting(key, value, comments.get(key, ""))

    defaults = config.Config()
    for section in config.SECTIONS:
        walk(getattr(defaults, section), section)
    return out


def get_value(cfg: config.Config, key: str):
    obj = cfg
    for part in key.split("."):
        obj = getattr(obj, part)
    return obj


def _raw_value(data: dict, key: str):
    """The value written in the file for ``key``, or KeyError."""
    obj = data
    for part in key.split("."):
        if not isinstance(obj, dict):
            raise KeyError(key)
        obj = obj[part]
    return obj


def same(a, b) -> bool:
    """Equal as settings: 3 == 3.0, but True is not 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return a == b


# ---------------------------------------------------------------------------- listing and checking
def describe(cfg: config.Config | None = None, path: Path | None = None) -> list[dict]:
    """One row per setting: key, value in force, default, whether the file sets it, help."""
    path = path or paths.config_path()
    cfg = cfg or config.load(path)
    data = _read_toml(path)[0] or {}
    rows = []
    for s in registry().values():
        value = get_value(cfg, s.key)
        try:
            _raw_value(data, s.key)
            in_file = True
        except KeyError:
            in_file = False
        rows.append(
            {
                "key": s.key,
                "value": value,
                "default": s.default,
                "changed": not same(value, s.default),
                "in_file": in_file,
                "live": s.live,
                "help": s.help,
            }
        )
    return rows


def check(path: Path | None = None) -> list[str]:
    """Problems in the settings file; an empty list means it is fine."""
    path = path or paths.config_path()
    data, error = _read_toml(path)
    if error:
        return [error]
    if data is None:
        return []
    problems = []
    reg = registry()

    def walk(table: dict, prefix: str) -> None:
        for k, v in table.items():
            key = f"{prefix}.{k}"
            if key in reg:
                continue
            if isinstance(v, dict) and any(r.startswith(key + ".") for r in reg):
                walk(v, key)
            else:
                problems.append(f"{key}: unknown setting (ignored)")

    for k, v in data.items():
        if k in ("outcome", "categories"):
            continue
        if k in config.SECTIONS and isinstance(v, dict):
            walk(v, k)
        else:
            problems.append(f"[{k}]: unknown section (ignored)")
    cfg = config.load(path)
    for s in reg.values():
        try:
            raw = _raw_value(data, s.key)
        except KeyError:
            continue
        value = get_value(cfg, s.key)
        if not same(raw, value):
            problems.append(
                f"{s.key}: {_format(raw)} is not valid here; using {_format(value)} instead"
            )
    return problems


def _read_toml(path: Path) -> tuple[dict | None, str | None]:
    """(data, None), (None, None) when the file is absent, or (None, error message)."""
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh), None
    except FileNotFoundError:
        return None, None
    except tomllib.TOMLDecodeError as exc:
        return None, f"{path}: not valid TOML ({exc})"
    except OSError as exc:
        return None, f"{path}: cannot be read ({exc.strerror})"


# ---------------------------------------------------------------------------- changing
def parse_value(raw: str, default):
    """Turn command-line text into a value of the setting's type, or raise SettingsError."""
    try:
        value = tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        value = raw  # a bare word: treat it as text
    if isinstance(default, bool):
        if isinstance(value, str) and value.lower() in ("on", "off", "yes", "no"):
            value = value.lower() in ("on", "yes")
        ok = isinstance(value, bool)
    elif isinstance(default, int):
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(default, float):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        value = float(value) if ok else value
    elif isinstance(default, str):
        ok = isinstance(value, str)
    elif isinstance(default, list):
        ok = isinstance(value, list)
    elif isinstance(default, dict):
        ok = isinstance(value, dict)
    else:
        ok = False
    if not ok:
        raise SettingsError(f"expected {_type_name(default)}, got {raw!r}")
    return value


def set_value(key: str, raw: str, path: Path | None = None) -> dict:
    """Change one setting in the file. Returns ``{key, old, new, backup, live}``.

    The edit keeps every other line and the comment on the changed line. The result is checked
    before it replaces the file: it must parse, hold the new value, and the value must survive
    validation (not fall back to its default). Otherwise SettingsError, and nothing changes.
    """
    path = path or paths.config_path()
    reg = registry()
    if key not in reg:
        close = [k for k in reg if key.split(".")[-1] == k.split(".")[-1]]
        hint = f" (did you mean {', '.join(close)}?)" if close else ""
        raise SettingsError(f"no setting called {key}{hint}")
    s = reg[key]
    value = parse_value(raw, s.default)
    exists = path.exists()
    text = path.read_text(encoding="utf-8") if exists else config.DEFAULT_TOML
    if exists:
        error = _read_toml(path)[1]
        if error:
            raise SettingsError(f"{error}; fix it first (see `agentprof settings check`)")
    old = get_value(config.load(path), key)
    new_text = _edit(text, s.section, s.leaf, _format(value))
    try:
        new_data = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"could not edit {key} safely ({exc}); edit {path} by hand") from exc
    try:
        written = _raw_value(new_data, key)
    except KeyError:
        written = None
    if not same(written, value):
        raise SettingsError(f"could not edit {key} safely; edit {path} by hand")
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(new_text, encoding="utf-8")
    try:
        effective = get_value(config.load(tmp), key)
        if not same(effective, value):
            raise SettingsError(
                f"{_format(value)} is not a valid value for {key} "
                f"(it would fall back to {_format(effective)}); nothing changed"
            )
        backup = _backup(path) if exists else None
        if exists:
            shutil.copymode(path, tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    write_guards_env(config.load(path))
    return {"key": key, "old": old, "new": value, "backup": backup, "live": s.live}


def _split_comment(rest: str) -> tuple[str, str]:
    """Split ``value  # comment`` into its value and comment, minding quoted strings."""
    quote = None
    i = 0
    while i < len(rest):
        c = rest[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'":
            quote = c
        elif c == "#":
            return rest[:i].rstrip(), rest[i:]
        i += 1
    return rest.rstrip(), ""


def _edit(text: str, section: str, leaf: str, literal: str) -> str:
    """Set ``leaf = literal`` in ``[section]``: replace the line, add it, or add the section."""
    lines = text.splitlines()
    header = re.compile(r"^\s*\[\s*([A-Za-z0-9_.\-\"' ]+?)\s*\]\s*(#.*)?$")
    start = None
    for i, line in enumerate(lines):
        m = header.match(line)
        if m and m.group(1).replace(" ", "") == section:
            start = i
            break
    if start is None:
        body = "\n".join(lines).rstrip("\n")
        return f"{body}\n\n[{section}]\n{leaf} = {literal}\n"
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].lstrip().startswith("["):
            end = j
            break
    key_re = re.compile(rf"^(\s*){re.escape(leaf)}(\s*)=(\s*)(.*)$")
    last_kv = start
    for j in range(start + 1, end):
        m = key_re.match(lines[j])
        if m:
            _, comment = _split_comment(m.group(4))
            head = f"{m.group(1)}{leaf}{m.group(2)}={m.group(3)}{literal}"
            if comment:
                # keep the comment in its column when the new value leaves room
                column = len(lines[j]) - len(comment)
                head += " " * max(1, column - len(head)) + comment
            lines[j] = head
            return "\n".join(lines) + "\n"
        if re.match(r"^\s*[A-Za-z0-9_\"'-]+\s*=", lines[j]):
            last_kv = j
    lines.insert(last_kv + 1, f"{leaf} = {literal}")
    return "\n".join(lines) + "\n"


def _backup(path: Path) -> Path:
    # Microseconds keep names unique and in time order, so pruning never frees a name that a
    # newer backup could then take.
    now = time.time()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f".{int(now * 1e6) % 10**6:06d}"
    dest = path.with_name(BACKUP_PREFIX + stamp)
    n = 1
    while dest.exists():
        n += 1
        dest = path.with_name(f"{BACKUP_PREFIX}{stamp}-{n}")
    shutil.copy2(path, dest)
    old = sorted(path.parent.glob(BACKUP_PREFIX + "*"))
    for p in old[:-BACKUPS_KEPT]:
        p.unlink(missing_ok=True)
    return dest


def _format(value) -> str:
    """A TOML literal for ``value``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_format(v) for v in value) + "]"
    if isinstance(value, dict):
        items = ", ".join(
            f"{k if _BARE_KEY.match(str(k)) else json.dumps(str(k))} = {_format(v)}"
            for k, v in value.items()
        )
        return "{ " + items + " }" if items else "{}"
    return json.dumps(value)


def display(value) -> str:
    """A value as shown to people (TOML spelling)."""
    return _format(value)


def _type_name(default) -> str:
    for t, name in (
        (bool, "true or false"),
        (int, "a whole number"),
        (float, "a number"),
        (str, "text"),
        (list, 'a list like ["a", "b"]'),
        (dict, "a table like { name = 1.0 }"),
    ):
        if isinstance(default, t):
            return name
    return "a value"


# ---------------------------------------------------------------------------- guards.env
def guards_env_path() -> Path:
    return paths.home() / "guards.env"


def guards_env_text(cfg: config.Config) -> str:
    lines = [
        "# Written by agentprof from config.toml. Change these with",
        "# `agentprof settings set <section>.<key> <value>`; edits here are overwritten.",
        "# An environment variable of the same name still wins for one command.",
    ]
    for name, (section, key) in config.GUARD_ENV.items():
        value = getattr(getattr(cfg, section), key)
        text = str(int(value)) if float(value).is_integer() else f"{float(value):g}"
        lines.append(f"{name}={text}")
    return "\n".join(lines) + "\n"


def write_guards_env(cfg: config.Config) -> bool:
    """Write guards.env if its content changed. Returns True when the file was (re)written."""
    path = guards_env_path()
    text = guards_env_text(cfg)
    try:
        if path.exists() and path.read_text(encoding="utf-8") == text:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o644)
        tmp.replace(path)
        return True
    except OSError:
        return False


def flat(cfg: config.Config) -> dict[str, object]:
    """Every setting's value in force, by dotted key."""
    return {k: get_value(cfg, k) for k in registry()}
