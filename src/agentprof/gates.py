"""``agentprof gate``: record a limiter decision made before any command exists.

Called by a limiter that *rejects* instead of queueing (on the target machine:
``~/.claude/hooks/pytest-guard.sh``)::

    agentprof gate --reason concurrency --running 8 --limit 8 --session "$session_id"

Writes one ``rejected`` line (``--decision warned`` for a warning that refused nothing) to a fresh side spool file (the collector ingests it into
``gate_event``). Like the wrapper it never touches SQLite and never fails loudly: a broken
telemetry path must not change the limiter's behaviour.
"""

from __future__ import annotations

import os
import time

from agentprof import clock, paths
from agentprof.jobs import events as ev
from agentprof.jobs.categories import sanitize_category
from agentprof.redact import hash_value

REASONS = ("concurrency", "memory_pressure", "workers", "coverage", "other")
# "rejected": a limiter refused or stopped a command. "warned": it only warned (the pytest
# watchdog's per-run warning line); never counted as a refusal.
DECISIONS = ("rejected", "warned")
# Refusals the agent waits out and retries (they delay the job), as opposed to refusals that
# require changing the command (-n too high, --cov).
RETRY_REASONS = ("concurrency", "memory_pressure")


def record(
    *,
    reason: str,
    category: str = "pytest",
    running: int | None = None,
    limit: int | None = None,
    session: str | None = None,
    cwd: str | None = None,
    source: str | None = None,
    decision: str = "rejected",
) -> bool:
    try:
        session = session or os.environ.get("CLAUDE_CODE_SESSION_ID")
        detail = {
            "decision": decision if decision in DECISIONS else "rejected",
            "reason": reason if reason in REASONS else "other",
            "category": sanitize_category(category),
            "claude_session_hash": hash_value(session) if session else None,
            "cwd_hash": hash_value(cwd) if cwd else None,
            "running": running,
            "limit": limit,
            "source": sanitize_category(source) if source else None,
        }
        attempt = ev.new_job_id()
        w = ev.SpoolWriter(
            str(paths.spool_dir()), attempt, side=f"gate-{os.getpid()}-{time.time_ns()}"
        )
        pair = clock.ClockPair.now()
        ok = w.emit(ev.REJECTED, pair.ts_utc, pair.mono_ns, detail)
        w.close()
        return ok
    except Exception:
        ev._debug("gate record failed")
        return False
