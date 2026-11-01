"""``agentprof note``: manual events (``granted``) and annotations, written to the spool.

Like the wrapper, this never writes SQLite: it appends one line to a side spool file
``<job_id>~note-<pid>-<ns>.jsonl`` that the collector ingests.

Job resolution when no job id is given: ``$AGENTPROF_JOB_ID``; otherwise the most recent
live spool file whose ``started`` pgid equals our process group, or whose session hash
matches ``CLAUDE_CODE_SESSION_ID``.
"""

from __future__ import annotations

import json
import os
import time

from agentprof import clock, paths
from agentprof.jobs import events as ev
from agentprof.redact import hash_value, redact_text


class NoteError(Exception):
    pass


def _resolve(job_id: str | None) -> str:
    if job_id and ev.is_valid_job_id(job_id):
        return job_id
    env = os.environ.get("AGENTPROF_JOB_ID")
    if env and ev.is_valid_job_id(env):
        return env
    spool = paths.spool_dir()
    if not spool.exists():
        raise NoteError("no job id given and no active jobs found")
    pgrp = os.getpgrp()
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    shash = hash_value(session) if session else None
    candidates = sorted(
        (p for p in spool.glob("*.jsonl") if not ev.is_side_file(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for p in candidates[:200]:
        try:
            for line in p.read_bytes().splitlines():
                obj = json.loads(line)
                d = obj.get("detail") or {}
                if obj.get("event") == ev.STARTED and d.get("pgid") == pgrp:
                    return obj["job_id"]
                if (
                    shash
                    and obj.get("event") == ev.REQUESTED
                    and d.get("claude_session_hash") == shash
                ):
                    return obj["job_id"]
        except (OSError, ValueError):
            continue
    raise NoteError("could not determine the job; pass a job id or set AGENTPROF_JOB_ID")


def add(job_id: str | None, text: str | None, event: str = "note") -> str:
    # Positional ambiguity: `agentprof note "some text"` -> job_id slot holds text.
    if job_id and not ev.is_valid_job_id(job_id):
        text = f"{job_id} {text}".strip() if text else job_id
        job_id = None
    jid = _resolve(job_id)
    if event not in (ev.NOTE, ev.GRANTED):
        raise NoteError(f"unsupported event {event!r}")
    detail = {}
    if text:
        detail["text"] = redact_text(text)
    w = ev.SpoolWriter(str(paths.spool_dir()), jid, side=f"note-{os.getpid()}-{time.time_ns()}")
    pair = clock.ClockPair.now()
    ok = w.emit(event, pair.ts_utc, pair.mono_ns, detail)
    w.close()
    if not ok:
        raise NoteError("could not write to the spool directory")
    return jid
