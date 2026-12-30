"""Machine health: what needs a person, for `agentprof watch` and the collector's banners.

It replaces the 30-minute machine watch a Claude session used to run by hand. Two parts:

* :func:`assess` is cheap: indexed SQL and the collector's status dict only. The collector
  runs it about once a minute, raises one banner when a finding appears, and lists the open
  findings in `agentprof status`.
* :func:`probe` is slow (the docker CLI, memcap's log); only `agentprof watch` runs it.

Each finding has a stable ``key`` (for change detection) and a ``message`` for people. The
lines are settings in ``[health]``. Read-only throughout.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from agentprof import clock, dockerctx, paths, procenv, sessions
from agentprof.config import Config

GIB = 1024**3
FORMAT = 1  # version of `agentprof watch --json`
SPELL_SCAN_ROWS = 4000  # host samples scanned back for an ongoing pressure spell (~5.5 h)
SPELL_BREAK_S = 60.0  # normal pressure this long ends a spell
_MEMCAP_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d) STOPPED .*?at ([\d.]+) GB.*? in (.+?): "
)


@dataclass(frozen=True)
class Finding:
    key: str  # stable while the condition lasts, e.g. "pressure.ongoing", "daemon.fseventsd"
    message: str


# ---------------------------------------------------------------------------- cheap checks
def assess(cfg: Config, store, status: dict, since_epoch: float) -> tuple[dict, list[Finding]]:
    """Details and findings from the database and the collector's status dict."""
    h = cfg.health
    since_utc = clock.utc_from_epoch(since_epoch)
    window_min = max((time.time() - since_epoch) / 60, 1.0)
    out: dict = {"since_utc": since_utc}
    found: list[Finding] = []
    conn = store.conn
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    host = conn.execute(
        "SELECT ts_utc, os_pressure_level, load1, load5, swap_used_u64, compressor_bytes_u64 "
        "FROM host_sample ORDER BY id DESC LIMIT 1"
    ).fetchone()
    ncpu = os.cpu_count() or 1
    if host is None:
        found.append(
            Finding("collector.no_samples", "no host samples yet: is the collector running?")
        )
    else:
        age = time.time() - clock.parse_utc(host["ts_utc"])
        swap = (host["swap_used_u64"] or 0) / GIB
        comp = (host["compressor_bytes_u64"] or 0) / GIB
        out["host"] = {
            "sample_age_s": round(age, 1), "pressure_level": host["os_pressure_level"],
            "load1": host["load1"], "load5": host["load5"], "cpus": ncpu,
            "swap_gb": round(swap, 1), "compressed_gb": round(comp, 1),
        }  # fmt: skip
        if age > h.stale_sample_s:
            found.append(Finding("collector.stale",
                                 f"newest sample is {age / 60:.0f} min old: the collector may be stuck"))  # fmt: skip
        if (host["os_pressure_level"] or 0) >= 4:
            found.append(Finding("pressure.critical", "memory pressure is CRITICAL"))
        if (host["load5"] or 0) >= h.load_per_cpu * ncpu:
            found.append(Finding("load.high", f"load {host['load5']:.0f} on {ncpu} CPUs"))
        if swap >= h.swap_gb:
            found.append(Finding("swap.high", f"swap {swap:.1f} GB in use"))
        if comp >= h.compressed_gb:
            found.append(Finding("compressed.high", f"{comp:.1f} GB of memory compressed"))
        spell = ongoing_spell_minutes(conn)
        out["host"]["pressure_spell_min"] = round(spell, 1)
        if spell >= h.pressure_minutes:
            found.append(Finding("pressure.ongoing",
                                 f"memory pressure at warning for {spell:.0f} min (still going)"))  # fmt: skip

    for name, w in (status.get("watch") or {}).items():
        if not isinstance(w, dict):
            continue
        out.setdefault("daemons", {})[name] = {"gb": w.get("gb") or 0, "over": bool(w.get("over"))}
        if w.get("over"):
            found.append(Finding(f"daemon.{name}",
                                 f"{name} {w.get('gb')} GB, over its {w.get('warn_gb')} GB line"))  # fmt: skip
    disk = status.get("disk") or {}
    if isinstance(disk, dict) and disk.get("free_gb") is not None:
        out["disk"] = {"free_gb": disk["free_gb"], "level": disk.get("level", "ok")}
        if disk.get("level") in ("clean", "urgent"):
            found.append(Finding(f"disk.{disk['level']}",
                                 f"disk {disk['free_gb']:g} GB free ({disk['level']})"))  # fmt: skip
    if (status.get("settings") or {}).get("error"):
        found.append(
            Finding("settings.error", "config.toml not loaded: run `agentprof settings check`")
        )

    if "pressure_incident" in tables:
        rows = conn.execute(
            "SELECT start_ts, duration_s, max_level, pattern FROM pressure_incident "
            "WHERE end_ts >= ? ORDER BY start_ts",
            (since_utc,),
        ).fetchall()
        out["incidents"] = [
            {"start_utc": r["start_ts"], "minutes": round(r["duration_s"] / 60, 1),
             "critical": r["max_level"] >= 4, "pattern": r["pattern"]}
            for r in rows
        ]  # fmt: skip
        long = [i for i in out["incidents"] if i["minutes"] >= h.pressure_minutes]
        if long:
            found.append(Finding("pressure.incident",
                                 f"memory pressure at warning for {max(i['minutes'] for i in long):.0f} "
                                 "min in one stretch"))  # fmt: skip
        if any(i["critical"] for i in out["incidents"]):
            found.append(
                Finding("pressure.incident_critical", "a pressure incident reached critical")
            )
    if "runaway" in tables:
        rows = conn.execute(
            "SELECT name, kind, label, peak_footprint_u64 FROM runaway WHERE last_seen_ts >= ? "
            "ORDER BY peak_footprint_u64 DESC",
            (since_utc,),
        ).fetchall()
        out["runaways"] = [
            {"name": r["name"], "kind": r["kind"], "label": r["label"],
             "peak_gb": round(r["peak_footprint_u64"] / GIB, 1)}
            for r in rows
        ]  # fmt: skip
        for r in out["runaways"]:
            if r["peak_gb"] >= h.runaway_gb:
                found.append(Finding(f"runaway.{r['name']}",
                                     f"runaway {r['name']} reached {r['peak_gb']:g} GB"))  # fmt: skip
                break  # the biggest is enough for a headline

    if "gate_event" in tables:
        rows = conn.execute(
            "SELECT source, reason, count(*) n FROM gate_event WHERE ts_utc >= ? "
            "GROUP BY 1, 2 ORDER BY 3 DESC",
            (since_utc,),
        ).fetchall()
        out["refusals"] = [
            {"source": r["source"], "reason": r["reason"], "n": r["n"]} for r in rows
        ]
        limit = max(1, round(h.refusals_per_30min * window_min / 30))
        rows = conn.execute(
            "SELECT claude_session_hash s, count(*) n FROM gate_event WHERE ts_utc >= ? "
            "AND claude_session_hash IS NOT NULL GROUP BY 1 HAVING n >= ? ORDER BY 2 DESC",
            (since_utc, limit),
        ).fetchall()
        out["repeat_refused_sessions"] = [{"session": r["s"][:8], "n": r["n"]} for r in rows]
        if rows:
            top = ", ".join(f"{r['s'][:8]} {r['n']}x" for r in rows[:3])
            more = f" and {len(rows) - 3} more" if len(rows) > 3 else ""
            found.append(Finding("guards.repeat", f"sessions refused over and over: {top}{more}"))

    st = status.get("steward") or {}
    if isinstance(st, dict):
        out["steward"] = {"off": bool(st.get("off")), "modes": {
            k: v.get("mode") for k, v in st.items() if isinstance(v, dict) and "mode" in v}}  # fmt: skip
        dc = st.get("docker_context") or {}
        if dc.get("mode") not in (None, "off") and dc.get("current") and dc.get("want"):
            out["docker"] = {"current": dc["current"], "want": dc["want"]}
            if dc["current"] != dc["want"]:
                found.append(Finding("docker.context",
                                     f"docker CLI is on {dc['current']}, not {dc['want']}"))  # fmt: skip
            if "not answering" in str(dc.get("waiting") or ""):
                found.append(Finding("docker.down", f"docker context {dc['want']} does not answer"))
        box, bcfg = st.get("docker_box") or {}, cfg.steward.docker_box
        box_ctx = bcfg.context or cfg.steward.docker_context.context
        if box.get("mode") not in (None, "off"):
            out["docker_box"] = {k: box.get(k) for k in ("answers", "failed", "channels")}
            if (box.get("failed") or 0) >= bcfg.failures:
                found.append(Finding("docker.box_down",
                                     f"{box_ctx} failed {box['failed']} probes in a row"))  # fmt: skip
            if (box.get("channels") or 0) >= bcfg.warn_channels:
                found.append(Finding("docker.channels",
                                     f"the {box_ctx} link holds {box['channels']} open channels"))  # fmt: skip
    if "action" in tables:
        out["actions"] = [
            {"ts_utc": a["ts_utc"], "name": a["name"], "outcome": a["outcome"], "mode": a["mode"]}
            for a in store.actions_since(since_utc)
        ]
        for a in out["actions"]:
            if a["outcome"] in ("failed", "not-verified", "needs-you"):
                found.append(
                    Finding(f"steward.{a['name']}", f"steward {a['name']}: {a['outcome']}")
                )
    return out, _dedupe(found)


def ongoing_spell_minutes(conn) -> float:
    """How long memory pressure has been at warning or worse up to the newest sample (0 when
    it is normal now). Dips shorter than a minute do not end a spell; a sampling gap does."""
    rows = conn.execute(
        "SELECT ts_utc, os_pressure_level FROM host_sample ORDER BY id DESC LIMIT ?",
        (SPELL_SCAN_ROWS,),
    ).fetchall()
    if not rows or (rows[0]["os_pressure_level"] or 0) < 2:
        return 0.0
    newest = clock.parse_utc(rows[0]["ts_utc"])
    start = prev = newest
    normal_since: float | None = None
    for r in rows:
        t = clock.parse_utc(r["ts_utc"])
        if prev - t > SPELL_BREAK_S:  # a sampling gap (sleep, collector stopped): stop here
            break
        prev = t
        if (r["os_pressure_level"] or 0) >= 2:
            start, normal_since = t, None
        else:
            normal_since = normal_since or t
            if normal_since - t >= SPELL_BREAK_S:
                break
    return (newest - start) / 60


def _dedupe(found: list[Finding]) -> list[Finding]:
    seen: set[str] = set()
    return [f for f in found if not (f.key in seen or seen.add(f.key))]


# ---------------------------------------------------------------------------- slow checks
def probe(cfg: Config, since_epoch: float, *, run=procenv.run) -> tuple[dict, list[Finding]]:
    """The docker context and whether it answers (when the steward keeps one), and memcap's
    stops. Seconds, not milliseconds: `agentprof watch` only."""
    out: dict = {}
    found: list[Finding] = []
    stops = memcap_stops(since_epoch, Path(cfg.health.memcap_log).expanduser())
    out["memcap_stops"] = stops
    if stops:
        found.append(Finding("memcap.stops", f"memcap stopped {len(stops)} test run(s)"))
    dc = cfg.steward.docker_context
    if dc.mode != "off":
        want = dc.context
        current = dockerctx.current_context()
        docker = procenv.which("docker")
        answers = None
        if docker is not None:
            try:
                r = run([docker, "--context", want, "info", "--format", "{{.ServerVersion}}"],
                        timeout=8)  # fmt: skip
                answers = r.returncode == 0
            except (OSError, subprocess.SubprocessError):
                answers = False
        out["docker"] = {"current": current, "want": want, "answers": answers}
        if current != want:
            found.append(Finding("docker.context", f"docker CLI is on {current}, not {want}"))
        elif answers is False:
            found.append(Finding("docker.down", f"docker context {want} does not answer"))
    return out, found


def memcap_stops(since_epoch: float, log: Path) -> list[dict]:
    """memcap's STOPPED lines since ``since_epoch``. memcap logs local time without an offset,
    so in the repeated hour after the autumn clock change a stop can be off by an hour."""
    out = []
    try:
        with open(log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 512 * 1024))  # the last 512 KB is plenty
            lines = fh.read().decode(errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        m = _MEMCAP_LINE.match(line)
        if not m:
            continue
        try:
            epoch = datetime.fromisoformat(m.group(1)).timestamp()  # naive = local time
        except ValueError:
            continue
        if epoch >= since_epoch:
            out.append(
                {"local": m.group(1), "gb": float(m.group(2)), "where": _project(m.group(3))}
            )
    return out


def _project(path: str) -> str:
    """``.../datum_api-tier1-b/Datum.Tests/bin/Debug/net10.0`` -> ``datum_api-tier1-b/Datum.Tests``:
    the two folders above a build output, or the last two parts of the path."""
    parts = Path(path).parts
    if "bin" in parts and parts.index("bin") >= 2:
        i = parts.index("bin")
        return "/".join(parts[i - 2 : i])
    return "/".join(parts[-2:])


# ---------------------------------------------------------------------------- the command
def read_status() -> dict:
    """The collector's status file, or {} when it is missing, unreadable or not an object."""
    try:
        data = json.loads(paths.status_file().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def gather(cfg: Config, store, since_epoch: float, *, run=procenv.run) -> dict:
    status = read_status()
    details, found = assess(cfg, store, status, since_epoch)
    slow, more = probe(cfg, since_epoch, run=run)
    if "docker" in slow:  # the live probe beats the steward's last look
        found = [f for f in found if not f.key.startswith("docker.")]
    details.update(slow)
    details["collector"] = {"pid": status.get("pid"), "running": _pid_alive(status.get("pid"))}
    if status and not details["collector"]["running"]:
        found.append(Finding("collector.down", "the collector is not running (`agentprof start`)"))
    found = _name_refused_sessions(details, found)
    details["format"] = FORMAT
    details["attention"] = [asdict(f) for f in _dedupe(found + more)]
    return details


def _name_refused_sessions(details: dict, found: list[Finding]) -> list[Finding]:
    """Name the sessions refused over and over, for the person running `agentprof watch`.

    Only here, never in :func:`assess`: the collector logs assess's findings to the database
    and they reach status.json, banners and `agentprof export`, which keep sessions as hashes.
    `watch` prints to the screen and stores nothing.
    """
    rows = details.get("repeat_refused_sessions") or []
    if not rows:
        return found
    try:
        names = sessions.describe({r["session"] for r in rows})
    except Exception:
        return found
    if not names:
        return found
    for r in rows:
        r.update(names.get(r["session"], {}))
    top = ", ".join(f"{sessions.label(r['session'], names.get(r['session']))} {r['n']}x"
                    for r in rows[:3])  # fmt: skip
    more = f" and {len(rows) - 3} more" if len(rows) > 3 else ""
    message = f"sessions refused over and over: {top}{more}"
    return [Finding(f.key, message) if f.key == "guards.repeat" else f for f in found]


def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def render(s: dict) -> str:
    def num(v, spec=".1f") -> str:
        return format(v, spec) if isinstance(v, (int, float)) else "?"

    lines = []
    h = s.get("host") or {}
    if h:
        level = {1: "normal", 2: "warning", 4: "CRITICAL"}.get(h.get("pressure_level"), "unknown")
        spell = h.get("pressure_spell_min") or 0
        lines.append(
            f"memory: {level}{f' for {spell:.0f} min' if spell else ''} · compressed "
            f"{num(h.get('compressed_gb'), 'g')} GB · swap {num(h.get('swap_gb'), 'g')} GB · "
            f"load {num(h.get('load1'))} on {h.get('cpus')} CPUs"
        )
    if s.get("disk"):
        lines.append(f"disk: {num(s['disk']['free_gb'], 'g')} GB free ({s['disk']['level']})")
    for name, d in (s.get("daemons") or {}).items():
        lines.append(f"{name}: {num(d['gb'], 'g')} GB" + (" (OVER its line)" if d["over"] else ""))
    inc = s.get("incidents") or []
    if inc:
        total = sum(i["minutes"] for i in inc)
        lines.append(f"pressure incidents: {len(inc)}, {total:.1f} min"
                     + (" (one reached critical)" if any(i["critical"] for i in inc) else ""))  # fmt: skip
    for r in (s.get("runaways") or [])[:3]:
        lines.append(f"runaway {r['kind']}: {r['name']} {num(r['peak_gb'], 'g')} GB "
                     f"({r['label'] or 'system'})")  # fmt: skip
    for m in s.get("memcap_stops") or []:
        lines.append(f"memcap stopped a test at {m['gb']:g} GB in {m['where']} ({m['local']})")
    if s.get("refusals"):
        lines.append("guard refusals: " + ", ".join(
            f"{r['n']} {r['source']}/{r['reason']}" for r in s["refusals"]))  # fmt: skip
    d = s.get("docker") or {}
    if d:
        ans = {True: " · answers", False: " · NOT answering", None: ""}[d.get("answers")]
        lines.append(f"docker: on {d['current']} (want {d['want']}){ans}")
    st = s.get("steward") or {}
    if st.get("off"):
        lines.append("steward: OFF")
    elif st.get("modes"):
        lines.append("steward: " + ", ".join(f"{k} {v}" for k, v in st["modes"].items()))
    for a in s.get("actions") or []:
        lines.append(f"action {a['ts_utc'][11:19]}Z {a['name']}: {a['outcome']} ({a['mode']})")
    att = [a["message"] for a in s.get("attention") or []]
    head = "NEEDS ATTENTION: " + "; ".join(att) if att else "all clear"
    return "\n".join(
        [f"agentprof watch since {s['since_utc'][:19]}Z: {head}", *("  " + x for x in lines)]
    )
