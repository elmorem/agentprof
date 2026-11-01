"""The single privacy choke point (spec §H.2).

Every value that is persisted (spool files, SQLite, exports) and that could carry user
content goes through a function in this module:

* :func:`redact_argv`      - job argv, by privacy level (``category`` | ``normalized`` | ``none``)
* :func:`redact_cmdline`   - sampled process command lines (only if ``store_cmdline``)
* :func:`redact_text`      - free text (notes)
* :func:`redact_detail`    - free-form event detail dictionaries
* :func:`hash_value`       - identifiers that are only kept as truncated hashes

Raw argv is never stored at any level. Kept dependency-light: the job wrapper imports it.
"""

from __future__ import annotations

import hashlib
import os
import re

REDACTED = "[REDACTED]"
PATH_PLACEHOLDER = "[PATH]"
ARGV_LEVELS = ("category", "normalized", "none")

MAX_ARG_LEN = 200
MAX_ARGV_LEN = 600
MAX_TEXT_LEN = 500

# Words that, appearing in an option or variable name, mark the value as a secret.
_SECRET_WORDS = r"(?:pass(?:word|wd|phrase)?|secret|token|api[-_]?key|apikey|access[-_]?key|private[-_]?key|auth|credential|cred|session[-_]?id|cookie|bearer|signature|sig)"

# --token=abc, --password:abc, -p=abc style.
_SECRET_OPT_VALUE_RE = re.compile(
    rf"^(?P<opt>-{{1,2}}[A-Za-z0-9_.-]*{_SECRET_WORDS}[A-Za-z0-9_.-]*)(?P<sep>[=:])(?P<val>.+)$",
    re.IGNORECASE,
)
# --token abc (value is the next argv element).
_SECRET_OPT_RE = re.compile(
    rf"^-{{1,2}}[A-Za-z0-9_.-]*{_SECRET_WORDS}[A-Za-z0-9_.-]*$", re.IGNORECASE
)
# NAME=value assignments where NAME looks secret (AWS_SECRET_ACCESS_KEY=..., GH_TOKEN=...).
_SECRET_ASSIGN_RE = re.compile(
    rf"(?P<name>\b[A-Za-z0-9_]*{_SECRET_WORDS}[A-Za-z0-9_]*)(?P<sep>=)(?P<val>[^\s&;]+)",
    re.IGNORECASE,
)
# scheme://user:password@host
_URL_CRED_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<cred>[^/@\s:]+(?::[^/@\s]*)?)@"
)
# Well-known token shapes.
_TOKEN_SHAPES_RE = re.compile(
    r"(?:"
    r"gh[pousr]_[A-Za-z0-9]{20,}"  # GitHub
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{16,}"  # OpenAI/Anthropic-style
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack
    r"|AKIA[0-9A-Z]{16}"  # AWS access key id
    r"|ASIA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"  # JWT
    r"|AIza[0-9A-Za-z_-]{30,}"  # Google API key
    r")"
)
# Long opaque blobs (base64/hex) are treated as secrets: hashes and tokens look alike.
_OPAQUE_RE = re.compile(r"[A-Za-z0-9+_=-]{40,}")
# Shell command substitution and env-var syntax.
_SUBST_RE = re.compile(r"\$\([^)]*\)?|`[^`]*`?")
_ENVVAR_RE = re.compile(r"\$\{[^}]*\}?|\$[A-Za-z_][A-Za-z0-9_]*")
_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_$\]:/.~-])/(?:[^\s/:=,;'\"]+/?)+")

# Absolute-path prefixes that are not user data and may be kept verbatim.
_SYSTEM_PREFIXES = (
    "/usr/",
    "/bin/",
    "/sbin/",
    "/opt/homebrew/bin/",
    "/opt/homebrew/opt/",
    "/System/",
    "/Library/Frameworks/",
    "/Library/Developer/",
    "/dev/",
)


def hash_value(value: str | bytes, length: int = 12) -> str:
    """Truncated SHA-256: used for cwd, exe paths and the Claude Code session id."""
    if isinstance(value, str):
        value = value.encode("utf-8", "surrogateescape")
    return hashlib.sha256(value).hexdigest()[:length]


def _compile_extra(patterns: list[str] | tuple[str, ...] | None) -> list[re.Pattern[str]]:
    compiled = []
    for pat in patterns or ():
        try:
            compiled.append(re.compile(pat))
        except re.error:
            # A bad user pattern must not disable redaction: redact everything instead.
            compiled.append(re.compile(r".+"))
    return compiled


def _replace_paths(text: str, home: str | None, repo_root: str | None) -> str:
    if repo_root and repo_root != "/":
        text = text.replace(repo_root.rstrip("/"), "$REPO")
    if home and home != "/":
        text = text.replace(home.rstrip("/"), "$HOME")

    def _path(m: re.Match[str]) -> str:
        p = m.group(0)
        if p.startswith(_SYSTEM_PREFIXES) or p in ("/", "/tmp", "/dev/null"):
            return p
        return PATH_PLACEHOLDER

    return _ABS_PATH_RE.sub(_path, text)


def _scrub(text: str, extra: list[re.Pattern[str]]) -> str:
    text = _SUBST_RE.sub(REDACTED, text)
    text = _URL_CRED_RE.sub(lambda m: f"{m.group('scheme')}{REDACTED}@", text)
    text = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group('name')}={REDACTED}", text)
    text = _TOKEN_SHAPES_RE.sub(REDACTED, text)
    text = _OPAQUE_RE.sub(REDACTED, text)
    text = _ENVVAR_RE.sub("$VAR", text)
    for pat in extra:
        text = pat.sub(REDACTED, text)
    return text


def normalize_argv(
    argv: list[str],
    *,
    home: str | None = None,
    repo_root: str | None = None,
    extra_patterns: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Opt-in ``normalized`` level: paths -> placeholders, secrets -> [REDACTED]."""
    if home is None:
        home = os.path.expanduser("~")
    extra = _compile_extra(extra_patterns)
    out: list[str] = []
    redact_next = False
    for idx, arg in enumerate(argv):
        if redact_next:
            out.append(REDACTED)
            redact_next = False
            continue
        if idx == 0:
            arg = os.path.basename(arg) or arg
        m = _SECRET_OPT_VALUE_RE.match(arg)
        if m:
            out.append(f"{m.group('opt')}{m.group('sep')}{REDACTED}")
            continue
        if _SECRET_OPT_RE.match(arg):
            out.append(arg)
            redact_next = True
            continue
        arg = _scrub(arg, extra)
        arg = _replace_paths(arg, home, repo_root)
        if len(arg) > MAX_ARG_LEN:
            arg = arg[:MAX_ARG_LEN] + "…"
        out.append(arg)
    joined = " ".join(out)
    if len(joined) > MAX_ARGV_LEN:
        joined = joined[:MAX_ARGV_LEN] + "…"
    return joined


def redact_argv(
    argv: list[str],
    level: str,
    *,
    home: str | None = None,
    repo_root: str | None = None,
    extra_patterns: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Return the value to persist as ``argv_redacted``.

    ``category`` (default) and ``none`` persist nothing beyond the category column;
    only the opt-in ``normalized`` level persists a (redacted) command line.
    Unknown levels fail closed (nothing stored).
    """
    if level != "normalized":
        return None
    return normalize_argv(argv, home=home, repo_root=repo_root, extra_patterns=extra_patterns)


def redact_cmdline(
    cmdline: list[str] | None,
    store_cmdline: bool,
    *,
    home: str | None = None,
    extra_patterns: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    if not store_cmdline or not cmdline:
        return None
    return normalize_argv(cmdline, home=home, extra_patterns=extra_patterns)


def redact_text(
    text: str | None,
    *,
    home: str | None = None,
    extra_patterns: list[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Free text (notes): secrets and paths removed, length bounded."""
    if text is None:
        return None
    if home is None:
        home = os.path.expanduser("~")
    text = _scrub(str(text), _compile_extra(extra_patterns))
    text = _replace_paths(text, home, None)
    if len(text) > MAX_TEXT_LEN:
        text = text[:MAX_TEXT_LEN] + "…"
    return text


# Detail keys whose values are produced by agentprof itself and are known-safe.
_SAFE_DETAIL_KEYS = frozenset(
    {
        "category",
        "argv_redacted",
        "cwd_hash",
        "repo_label",
        "claude_session_hash",
        "pgid",
        "wrapper_pid",
        "wrapper_pgid",
        "child_pid",
        "exit_code",
        "signal_number",
        "signal_name",
        "outcome",
        "classification",
        "rusage_user_s",
        "rusage_sys_s",
        "rusage_maxrss_bytes",
        "signals_received",
        "exec_errno",
        "reason",
        "synthesized",
        "events_dropped",
        "nested",
        "tty",
        "decision",
        "running",
        "limit",
        "source",
    }
)


def redact_detail(detail: dict | None, **kwargs) -> dict:
    """Pass known-safe keys through; run any other string value through :func:`redact_text`."""
    if not detail:
        return {}
    out: dict = {}
    for key, value in detail.items():
        key = str(key)[:64]
        if key in _SAFE_DETAIL_KEYS:
            out[key] = value
        elif isinstance(value, str):
            out[key] = redact_text(value, **kwargs)
        elif isinstance(value, (int, float, bool)) or value is None:
            out[key] = value
        else:
            out[key] = redact_text(str(value), **kwargs)
    return out
