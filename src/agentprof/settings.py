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

import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import tempfile
import time
import tomllib
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path

from agentprof import config, paths

BACKUP_PREFIX = "config.toml.settings-bak-"
BACKUPS_KEPT = 20
# Sections the running collector applies without a restart; the rest take effect at its next start.
LIVE_SECTIONS = frozenset({"guards", "limiter", "steward", "health"})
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
    cfg = cfg or config.load_safe(path)[0]
    data = read_toml(path)[0] or {}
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
    data, error = read_toml(path)
    if error:
        return [error]
    if data is None:
        return []
    return check_data(data)


def check_data(data: dict) -> list[str]:
    """Problems in already-parsed settings: unknown names, and values that validation replaces
    with defaults. Compared without the AGENTPROF_INTERVAL_* overrides, which are not errors."""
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
    cfg = config.from_data(data, None, apply_env=False)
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
    rules = (data.get("roles") or {}).get("rules") if isinstance(data.get("roles"), dict) else None
    if isinstance(rules, list):
        from agentprof.roles import config_problems

        problems.extend(f"{p} (rule ignored)" for p in config_problems(rules))
    return problems


def read_toml(path: Path) -> tuple[dict | None, str | None]:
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
        ok = (
            isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        )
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
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        try:
            backup, old = _replace_value(path, s, value)
        except SettingsError:
            raise
        except Exception as exc:  # an odd file must give a message, not a traceback
            raise SettingsError(f"could not change {key}: {exc!r}; nothing changed") from exc
    write_guards_env(config.load_safe(path)[0])
    return {"key": key, "old": old, "new": value, "backup": backup, "live": s.live}


@contextlib.contextmanager
def _locked(path: Path):
    """Serialize read-edit-replace of the settings file between concurrent `settings set`s."""
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _replace_value(path: Path, s: Setting, value) -> tuple[Path | None, object]:
    """The edit itself, under the lock. Returns (backup, old value)."""
    key = s.key
    exists = path.exists()
    if exists:
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()  # newline="": CRLF files stay CRLF
        data, error = read_toml(path)
        if error:
            raise SettingsError(f"{error}; fix it first (see `agentprof settings check`)")
    else:
        text, data = config.DEFAULT_TOML, None
    old = get_value(config.from_data(data, None, apply_env=False), key)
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
        raise SettingsError(
            f"could not edit {key} safely (a multi-line value or an unusual layout near it); "
            f"edit {path} by hand"
        )
    effective = get_value(config.from_data(new_data, None, apply_env=False), key)
    if not same(effective, value):
        raise SettingsError(
            f"{_format(value)} is not a valid value for {key} "
            f"(it would fall back to {_format(effective)}); nothing changed"
        )
    backup = _backup(path) if exists else None
    _atomic_write(path, new_text, mode_from=path if exists else None)
    return backup, old


def _atomic_write(
    path: Path, text: str, *, mode_from: Path | None = None, mode: int = 0o644
) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode_from is not None:
            shutil.copymode(mode_from, tmp)
        else:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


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
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    header = re.compile(r"^\s*\[\s*([A-Za-z0-9_.\-\"' ]+?)\s*\]\s*(#.*)?$")
    start = None
    for i, line in enumerate(lines):
        m = header.match(line)
        if m and m.group(1).replace(" ", "") == section:
            start = i
            break
    if start is None:
        body = eol.join(lines).rstrip("\r\n")
        return f"{body}{eol}{eol}[{section}]{eol}{leaf} = {literal}{eol}"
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
            return eol.join(lines) + eol
        if re.match(r"^\s*[A-Za-z0-9_\"'-]+\s*=", lines[j]):
            last_kv = j
    lines.insert(last_kv + 1, f"{leaf} = {literal}")
    return eol.join(lines) + eol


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


GUARDS_ENV_FORMAT = 1


def guards_env_text(cfg: config.Config) -> str:
    lines = [
        f"# format: {GUARDS_ENV_FORMAT}",
        "# Written by agentprof from config.toml. Change these with",
        "# `agentprof settings set <section>.<key> <value>`; edits here are overwritten.",
        "# An environment variable of the same name still wins for one command. While agentprof",
        "# is stopped the guards keep these values; without this file they use their own defaults.",
    ]
    for name, value in guard_values(cfg).items():
        lines.append(f"{name}={value}")
    return "\n".join(lines) + "\n"


def guard_values(cfg: config.Config) -> dict[str, str]:
    """guards.env name -> value as written (whole numbers without a decimal point)."""
    out = {}
    for name, (section, key) in config.GUARD_ENV.items():
        value = getattr(getattr(cfg, section), key)
        out[name] = str(int(value)) if float(value).is_integer() else f"{float(value):g}"
    return out


def guards_differing_from_defaults(cfg: config.Config) -> dict[str, tuple[str, str]]:
    """guards.env names whose value is not the guard's built-in default: name -> (value, default).
    The guards' own defaults are the same as agentprof's."""
    now, default = guard_values(cfg), guard_values(config.Config())
    return {k: (now[k], default[k]) for k in now if now[k] != default[k]}


def write_guards_env(cfg: config.Config) -> str:
    """Write guards.env when its content changed: "written", "unchanged" or "error"."""
    path = guards_env_path()
    text = guards_env_text(cfg)
    try:
        if path.exists() and path.read_text(encoding="utf-8") == text:
            return "unchanged"
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, text, mode=0o644)
        return "written"
    except OSError:
        return "error"


def flat(cfg: config.Config) -> dict[str, object]:
    """Every setting's value in force, by dotted key, plus the outcome rules and extra
    categories (whole tables, which are not settings with defaults of their own)."""
    out = {k: get_value(cfg, k) for k in registry()}
    out["outcome"] = cfg.outcome
    out["categories.extra"] = cfg.categories_extra
    return out
