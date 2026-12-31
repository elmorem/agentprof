"""Name the Claude Code sessions behind hashed session ids.

agentprof stores a session only as ``sha256(session id)[:12]`` (``redact.hash_value``). A
report that says "session aedaaf5f was refused 15 times" cannot be acted on: on 2026-12-30
it took a manual search to learn that was DM-3a working in dash-agents-dm-3a-8821.

Claude Code keeps each session's transcript as ``~/.claude/projects/<dir>/<session id>.jsonl``,
so hashing recent transcript names finds the session, and the transcript's own lines give
its title (``aiTitle``) and working folder (``cwd``). This only reads local files the user
already has, and only the tail of matching transcripts.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from agentprof.redact import hash_value

MAX_AGE_S = 3 * 24 * 3600  # only transcripts written in the last 3 days
TAIL_BYTES = 512 * 1024  # title and cwd are near the end of a long transcript
TITLE_MAX = 60


def projects_dir() -> Path:
    env = os.environ.get("AGENTPROF_CLAUDE_PROJECTS")
    return Path(env).expanduser() if env else Path.home() / ".claude" / "projects"


def _tail_fields(path: Path) -> dict[str, str]:
    """Last ``aiTitle`` and ``cwd`` found in the transcript's tail."""
    out: dict[str, str] = {}
    try:
        with path.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - TAIL_BYTES))
            lines = fh.read().splitlines()
    except OSError:
        return out
    for raw in reversed(lines):
        if "title" in out and "cwd" in out:
            break
        if b'"aiTitle"' not in raw and b'"cwd"' not in raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue  # the first line of the tail is usually cut in half
        if not isinstance(obj, dict):
            continue
        if "title" not in out and isinstance(obj.get("aiTitle"), str) and obj["aiTitle"]:
            out["title"] = obj["aiTitle"].strip()[:TITLE_MAX]
        if "cwd" not in out and isinstance(obj.get("cwd"), str) and obj["cwd"]:
            out["cwd"] = obj["cwd"]
    return out


CACHE_S = 10 * 60  # the collector asks about once a minute; titles rarely change
_cache: dict[str, tuple[float, dict[str, str]]] = {}


def describe(hashes: list[str] | set[str], now: float | None = None) -> dict[str, dict[str, str]]:
    """Map each hash (or 8+ character hash prefix) to ``{"title", "folder"}`` where found.

    Answers (including "not found") are cached for CACHE_S, so a report that runs every
    minute scans the transcripts at most once per ten minutes per session.
    """
    t = time.time() if now is None else now
    wanted = {h for h in hashes if h and len(h) >= 8}
    cached = {h: _cache[h][1] for h in wanted if h in _cache and t - _cache[h][0] < CACHE_S}
    missing = wanted - cached.keys()
    fresh = _scan(set(missing), t) if missing else {}
    for h in missing:
        _cache[h] = (t, fresh.get(h, {}))
    return {h: v for h, v in {**cached, **fresh}.items() if v}


def _scan(wanted: set[str], now: float) -> dict[str, dict[str, str]]:
    if not wanted:
        return {}
    root = projects_dir()
    if not root.is_dir():
        return {}
    cutoff = now - MAX_AGE_S
    found: dict[str, dict[str, str]] = {}
    try:
        project_dirs = [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return {}
    for pdir in project_dirs:
        try:
            files = list(pdir.glob("*.jsonl"))
        except OSError:
            continue
        for f in files:
            try:
                if f.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            full = hash_value(f.stem)
            match = next((h for h in wanted if full.startswith(h)), None)
            if match is None:
                continue
            fields = _tail_fields(f)
            info: dict[str, str] = {}
            if fields.get("title"):
                info["title"] = fields["title"]
            if fields.get("cwd"):
                info["folder"] = Path(fields["cwd"]).name
            found[match] = info
            wanted.discard(match)
            if not wanted:
                return found
    return found


def label(session_hash: str, info: dict[str, str] | None) -> str:
    """Short name for reports: the folder (and title) when known, else the hash prefix."""
    short = session_hash[:8]
    if not info:
        return short
    folder, title = info.get("folder"), info.get("title")
    if folder and title:
        return f"{title} ({folder})"
    return folder or title or short
