"""Job event contract (spec §D.3): JSONL spool lines, encoding/decoding, spool naming.

One spool file per writer. The job wrapper writes ``<job_id>.jsonl``; side writers
(``agentprof note``, a nested wrapper marking ``granted``) write
``<job_id>~<suffix>.jsonl``. Each line is written with a single ``os.write`` call.

Dependency-light: imported by the job wrapper.
"""

from __future__ import annotations

import json
import os

CONTRACT_VERSION = 1

REQUESTED = "requested"
GRANTED = "granted"
STARTED = "started"
FINISHED = "finished"
CANCELLED = "cancelled"
NOTE = "note"
# A limiter refused to let a command run (no job exists). `job_id` is a fresh id for the
# attempt; the ingester stores it in `gate_event`, never in `job`.
REJECTED = "rejected"

KNOWN_EVENTS = frozenset({REQUESTED, GRANTED, STARTED, FINISHED, CANCELLED, NOTE, REJECTED})
TERMINAL_EVENTS = frozenset({FINISHED, CANCELLED})

MAX_EVENTS_PER_JOB = 32
MAX_LINE_BYTES = 1024
SPOOL_SUFFIX = ".jsonl"
SIDE_SEPARATOR = "~"


def new_job_id() -> str:
    """UUID4 without importing the uuid module (keeps wrapper startup cheap)."""
    b = bytearray(os.urandom(16))
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    h = b.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def is_valid_job_id(value: str) -> bool:
    if len(value) != 36:
        return False
    parts = value.split("-")
    if [len(p) for p in parts] != [8, 4, 4, 4, 12]:
        return False
    try:
        int(value.replace("-", ""), 16)
    except ValueError:
        return False
    return True


def spool_filename(job_id: str, side: str | None = None) -> str:
    if side:
        return f"{job_id}{SIDE_SEPARATOR}{side}{SPOOL_SUFFIX}"
    return f"{job_id}{SPOOL_SUFFIX}"


def job_id_from_filename(name: str) -> str | None:
    if not name.endswith(SPOOL_SUFFIX):
        return None
    stem = name[: -len(SPOOL_SUFFIX)]
    job_id = stem.split(SIDE_SEPARATOR, 1)[0]
    return job_id if is_valid_job_id(job_id) else None


def is_side_file(name: str) -> bool:
    return SIDE_SEPARATOR in name


def encode(job_id: str, event: str, ts_utc: str, mono_ns: int, detail: dict | None = None) -> bytes:
    line = json.dumps(
        {
            "v": CONTRACT_VERSION,
            "job_id": job_id,
            "ts_utc": ts_utc,
            "mono_ns": int(mono_ns),
            "event": event,
            "detail": detail or {},
        },
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    if len(line) >= MAX_LINE_BYTES:
        # Keep the event, drop the oversized detail (never truncate mid-JSON).
        line = json.dumps(
            {
                "v": CONTRACT_VERSION,
                "job_id": job_id,
                "ts_utc": ts_utc,
                "mono_ns": int(mono_ns),
                "event": event,
                "detail": {"reason": "detail_too_large"},
            },
            separators=(",", ":"),
        ).encode("ascii")
    return line + b"\n"


class DecodeResult:
    __slots__ = ("bad_lines", "consumed", "events", "trailing_partial")

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.bad_lines: int = 0
        self.consumed: int = 0  # bytes up to and including the last complete newline
        self.trailing_partial: bool = False


def decode(data: bytes) -> DecodeResult:
    """Decode complete lines; a trailing partial line (crash mid-write) is left unconsumed."""
    res = DecodeResult()
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        res.trailing_partial = bool(data)
        return res
    res.consumed = last_nl + 1
    res.trailing_partial = res.consumed < len(data)
    for raw in data[: res.consumed].split(b"\n"):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            res.bad_lines += 1
            continue
        if not isinstance(obj, dict) or not _well_formed(obj):
            res.bad_lines += 1
            continue
        res.events.append(obj)
    return res


def _well_formed(obj: dict) -> bool:
    return (
        isinstance(obj.get("job_id"), str)
        and isinstance(obj.get("event"), str)
        and isinstance(obj.get("ts_utc"), str)
        and isinstance(obj.get("mono_ns"), int)
        and isinstance(obj.get("detail", {}), dict)
    )


class SpoolWriter:
    """Append-only writer for one spool file. Never raises: telemetry must not break jobs."""

    def __init__(self, spool_dir: str, job_id: str, side: str | None = None) -> None:
        self.path = os.path.join(spool_dir, spool_filename(job_id, side))
        self.job_id = job_id
        self.count = 0
        self.dropped = 0
        self.ok = True
        self._fd: int | None = None
        self._spool_dir = spool_dir

    def _open(self) -> int:
        if self._fd is None:
            os.makedirs(self._spool_dir, exist_ok=True)
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return self._fd

    def emit(self, event: str, ts_utc: str, mono_ns: int, detail: dict | None = None) -> bool:
        if not self.ok:
            return False
        try:
            if self.count >= MAX_EVENTS_PER_JOB - 1 and event not in TERMINAL_EVENTS:
                # Reserve the last slot for the terminal event; beyond that, count only.
                self.dropped += 1
                return False
            if self.count >= MAX_EVENTS_PER_JOB:
                self.dropped += 1
                return False
            if self.dropped and event in TERMINAL_EVENTS:
                detail = dict(detail or {})
                detail["events_dropped"] = self.dropped
            os.write(self._open(), encode(self.job_id, event, ts_utc, mono_ns, detail))
            self.count += 1
            return True
        except Exception:
            self.ok = False
            _debug("spool write failed")
            return False

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


def _debug(msg: str) -> None:
    if os.environ.get("AGENTPROF_DEBUG") == "1":
        try:
            import traceback

            os.write(2, f"agentprof: {msg}\n{traceback.format_exc()}".encode(errors="replace"))
        except Exception:
            pass
