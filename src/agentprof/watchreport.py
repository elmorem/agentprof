"""`agentprof watch`: one short health summary of the machine, for a person or a scheduled check.

It replaces the 30-minute machine watch a Claude session used to run by hand (memory, load,
swap, disk, watched daemons, pressure incidents and runaways, memcap stops, guard refusals,
Docker, the steward). Read-only: it reads the database, the collector's status file and the
memcap log, and asks the docker CLI one question. Every finding that needs a person is listed
under ``attention``; the command exits 1 when there is any.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from agentprof import clock, paths, procenv
from agentprof.config import Config

GIB = 1024**3
MEMCAP_LOG = Path("~/Library/Logs/memcap.log").expanduser()
REPEAT_REFUSALS = 10  # one session refused this often in the window is flagged
_MEMCAP_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d) STOPPED .*?at ([\d.]+) GB.*? in (\S+)"
)


def gather(cfg: Config, store, since_epoch: float, *, run=procenv.run) -> dict:
    since_utc = clock.utc_from_epoch(since_epoch)
    out: dict = {"since_utc": since_utc, "attention": []}
    att = out["attention"]

    host = store.conn.execute(
        "SELECT ts_utc, os_pressure_level, load1, swap_used_u64, compressor_bytes_u64 "
        "FROM host_sample ORDER BY id DESC LIMIT 1"
    ).fetchone()
    ncpu = os.cpu_count() or 1
    if host is None:
        att.append("no host samples yet: is the collector running?")
    else:
        age = time.time() - clock.parse_utc(host["ts_utc"])
        out["host"] = {
            "sample_age_s": round(age, 1),
            "pressure_level": host["os_pressure_level"],
            "load1": host["load1"],
            "cpus": ncpu,
            "swap_gb": round((host["swap_used_u64"] or 0) / GIB, 1),
            "compressed_gb": round((host["compressor_bytes_u64"] or 0) / GIB, 1),
        }
        if age > 120:
            att.append(f"last host sample is {age / 60:.0f} min old: the collector may be stuck")
        if (host["os_pressure_level"] or 0) >= 4:
            att.append("memory pressure is CRITICAL")
        if (host["load1"] or 0) >= 3 * ncpu:
            att.append(f"load {host['load1']:.0f} on {ncpu} CPUs")

    status = _status_file()
    out["collector"] = {"running": bool(status), "pid": status.get("pid")}
    for name, w in (status.get("watch") or {}).items():
        out.setdefault("daemons", {})[name] = {"gb": w.get("gb", 0), "over": bool(w.get("over"))}
        if w.get("over"):
            att.append(f"{name} {w.get('gb')} GB, over its {w.get('warn_gb')} GB line "
                       f"since {w.get('since_utc')}")  # fmt: skip
    disk = status.get("disk") or {}
    if disk.get("free_gb") is not None:
        out["disk"] = {"free_gb": disk["free_gb"], "level": disk.get("level", "ok")}
        if disk.get("level") in ("clean", "urgent"):
            att.append(f"disk {disk['free_gb']:g} GB free ({disk['level']})")
    settings_st = status.get("settings") or {}
    if settings_st.get("error"):
        att.append("config.toml not loaded: run `agentprof settings check`")

    incidents = store.conn.execute(
        "SELECT start_ts, duration_s, max_level, pattern FROM pressure_incident "
        "WHERE end_ts >= ? ORDER BY start_ts",
        (since_utc,),
    ).fetchall()
    out["incidents"] = [
        {"start_utc": r["start_ts"], "minutes": round(r["duration_s"] / 60, 1),
         "critical": r["max_level"] >= 4, "pattern": r["pattern"]}
        for r in incidents
    ]  # fmt: skip
    if any(i["critical"] for i in out["incidents"]):
        att.append("a pressure incident reached critical")
    long = [i for i in out["incidents"] if i["minutes"] >= 15]
    if long:
        att.append(f"pressure at warning for {max(i['minutes'] for i in long):.0f} min")
    runaways = store.conn.execute(
        "SELECT name, kind, label, peak_footprint_u64 FROM runaway WHERE flagged_ts >= ? "
        "ORDER BY peak_footprint_u64 DESC",
        (since_utc,),
    ).fetchall()
    out["runaways"] = [
        {"name": r["name"], "kind": r["kind"], "label": r["label"],
         "peak_gb": round(r["peak_footprint_u64"] / GIB, 1)}
        for r in runaways
    ]  # fmt: skip

    out["memcap_stops"] = memcap_stops(since_epoch)
    if out["memcap_stops"]:
        att.append(f"memcap stopped {len(out['memcap_stops'])} test run(s)")

    refusals = store.conn.execute(
        "SELECT source, reason, count(*) n FROM gate_event WHERE ts_utc >= ? "
        "GROUP BY 1, 2 ORDER BY 3 DESC",
        (since_utc,),
    ).fetchall()
    out["refusals"] = [
        {"source": r["source"], "reason": r["reason"], "n": r["n"]} for r in refusals
    ]
    repeat = store.conn.execute(
        "SELECT claude_session_hash s, count(*) n FROM gate_event WHERE ts_utc >= ? "
        "AND claude_session_hash IS NOT NULL GROUP BY 1 HAVING n >= ? ORDER BY 2 DESC",
        (since_utc, REPEAT_REFUSALS),
    ).fetchall()
    out["repeat_refused_sessions"] = [{"session": r["s"][:8], "n": r["n"]} for r in repeat]
    rep_s = out["repeat_refused_sessions"]
    if rep_s:
        top = ", ".join(f"{r['session']} {r['n']}x" for r in rep_s[:3])
        more = f" and {len(rep_s) - 3} more" if len(rep_s) > 3 else ""
        att.append(f"sessions refused over and over: {top}{more}")

    out["docker"] = docker_state(cfg, run=run)
    if out["docker"].get("problem"):
        att.append(out["docker"]["problem"])

    steward = status.get("steward") or {}
    out["steward"] = {"off": steward.get("off"), "modes": {
        k: v.get("mode") for k, v in steward.items() if isinstance(v, dict) and "mode" in v}}  # fmt: skip
    try:
        acts = store.actions_since(since_utc)
    except Exception:
        acts = []
    out["actions"] = [{"ts_utc": a["ts_utc"], "name": a["name"], "outcome": a["outcome"],
                       "mode": a["mode"]} for a in acts]  # fmt: skip
    for a in out["actions"]:
        if a["outcome"] in ("failed", "not-verified", "needs-you"):
            att.append(f"steward {a['name']}: {a['outcome']}")
    return out


def _status_file() -> dict:
    try:
        return json.loads(paths.status_file().read_text())
    except (OSError, ValueError):
        return {}


def memcap_stops(since_epoch: float, log: Path = MEMCAP_LOG) -> list[dict]:
    """memcap's STOPPED lines since ``since_epoch`` (its log uses local time)."""
    out = []
    try:
        lines = log.read_text(errors="replace").splitlines()[-2000:]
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
    the folder above a build output, or the last two parts of the path."""
    parts = Path(path).parts
    if "bin" in parts and parts.index("bin") >= 2:
        i = parts.index("bin")
        return "/".join(parts[i - 2 : i])
    return "/".join(parts[-2:])


def docker_state(cfg: Config, *, run=procenv.run) -> dict:
    """The docker CLI's context, and whether the context the steward keeps answers."""
    from agentprof.steward import DockerContext

    want = cfg.steward.docker_context.context
    state: dict = {"current": DockerContext().current(), "want": want}
    docker = procenv.which("docker")
    if docker is None:
        state["answers"] = None
        return state
    try:
        r = run([docker, "--context", want, "info", "--format", "{{.ServerVersion}}"], timeout=8)
        state["answers"] = r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        state["answers"] = False
    if state["current"] != want:
        state["problem"] = f"docker CLI is on {state['current']}, not {want}"
    elif state["answers"] is False:
        state["problem"] = f"docker context {want} does not answer"
    return state


def render(s: dict) -> str:
    lines = []
    h = s.get("host") or {}
    if h:
        level = {1: "normal", 2: "warning", 4: "CRITICAL"}.get(
            h["pressure_level"], h["pressure_level"]
        )
        lines.append(f"memory: {level} · compressed {h['compressed_gb']:g} GB · swap {h['swap_gb']:g} GB"
                     f" · load {h['load1']:.1f} on {h['cpus']} CPUs")  # fmt: skip
    if s.get("disk"):
        lines.append(f"disk: {s['disk']['free_gb']:g} GB free ({s['disk']['level']})")
    for name, d in (s.get("daemons") or {}).items():
        lines.append(f"{name}: {d['gb']:g} GB" + (" (OVER its line)" if d["over"] else ""))
    inc = s.get("incidents") or []
    if inc:
        total = sum(i["minutes"] for i in inc)
        lines.append(f"pressure incidents: {len(inc)}, {total:.1f} min"
                     + (" (one reached critical)" if any(i["critical"] for i in inc) else ""))  # fmt: skip
    for r in (s.get("runaways") or [])[:3]:
        lines.append(
            f"runaway {r['kind']}: {r['name']} {r['peak_gb']:g} GB ({r['label'] or 'system'})"
        )
    for m in s.get("memcap_stops") or []:
        lines.append(f"memcap stopped a test at {m['gb']:g} GB in {m['where']} ({m['local']})")
    refusals = s.get("refusals") or []
    if refusals:
        lines.append("guard refusals: " + ", ".join(
            f"{r['n']} {r['source']}/{r['reason']}" for r in refusals))  # fmt: skip
    d = s.get("docker") or {}
    if d:
        ans = {True: "answers", False: "NOT answering", None: "docker CLI not found"}[
            d.get("answers")
        ]
        lines.append(f"docker: on {d['current']} · {d['want']} {ans}")
    st = s.get("steward") or {}
    if st.get("off"):
        lines.append("steward: OFF")
    elif st.get("modes"):
        lines.append("steward: " + ", ".join(f"{k} {v}" for k, v in st["modes"].items()))
    for a in s.get("actions") or []:
        lines.append(f"action {a['ts_utc'][11:19]}Z {a['name']}: {a['outcome']} ({a['mode']})")
    att = s.get("attention") or []
    head = "NEEDS ATTENTION: " + "; ".join(att) if att else "all clear"
    return "\n".join(
        [f"agentprof watch since {s['since_utc'][:19]}Z: {head}", *("  " + x for x in lines)]
    )
