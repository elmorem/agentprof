"""Command-line entry point (spec §E.1).

``agentprof run`` takes a fast path that avoids argparse and every heavy import: it is on
the hot path of every wrapped command.
"""

from __future__ import annotations

import os
import sys


# ---------------------------------------------------------------------------- run fast path
def _run_fast(args: list[str]) -> int:
    category = repo = None
    new_job = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if a in ("--category", "--repo") and i + 1 < len(args):
            if a == "--category":
                category = args[i + 1]
            else:
                repo = args[i + 1]
            i += 2
            continue
        if a.startswith("--category="):
            category = a.split("=", 1)[1]
        elif a.startswith("--repo="):
            repo = a.split("=", 1)[1]
        elif a == "--new-job":
            new_job = True
        elif a in ("-h", "--help"):
            sys.stdout.write(
                "usage: agentprof run [--category NAME] [--repo LABEL] [--new-job] -- <command> [args...]\n"
            )
            return 0
        else:
            break  # first non-option: the command starts here
        i += 1
    from agentprof.jobs.wrapper import run

    return run(args[i:], category=category, repo=repo, new_job=new_job)


# ---------------------------------------------------------------------------- commands
def cmd_doctor(a) -> int:
    from agentprof import config

    if a.overhead:
        from agentprof import overhead

        res = overhead.run(
            seconds=a.seconds,
            wrapper_runs=a.wrapper_runs,
            progress=(lambda _m: None) if a.json else (lambda m: print(m, file=sys.stderr)),
        )
        if a.json:
            import json

            print(json.dumps(res, indent=2, default=str))
        else:
            print(overhead.render(res), end="")
        return 0
    from agentprof import discovery

    rep = discovery.inventory(config.load())
    if a.json:
        import json

        print(json.dumps(rep, indent=2, default=str))
    else:
        print(discovery.render_text(rep), end="")
    return 0


def cmd_start(a) -> int:
    from agentprof import collector, config, paths, service

    cfg, error = config.load_safe()
    if error:
        print(f"warning: {error}\n  the collector runs on default settings until this is fixed "
              "(`agentprof settings check`)", file=sys.stderr)  # fmt: skip
    config.write_default()
    collector.clear_crash_state()
    if a.foreground:
        print(f"agentprof collector (foreground) writing to {paths.db_path()}; Ctrl-C to stop.")
        return collector.run_collector(cfg, duration_s=a.duration)
    ok, msg = service.start()
    print(msg)
    return 0 if ok else 1


def cmd_stop(_a) -> int:
    from agentprof import service

    ok, msg = service.stop()
    print(msg)
    return 0 if ok else 1


def cmd_collect(a) -> int:
    from agentprof import collector, config

    # A settings file that does not parse must not stop the collector (a LaunchAgent restart
    # loop): run on defaults; the collector reports the error in its log, status and a banner.
    cfg, _error = config.load_safe()
    return collector.run_collector(cfg, duration_s=a.duration, max_cycles=a.max_cycles)


def cmd_status(a) -> int:
    import json
    import time

    from agentprof import clock, paths, service
    from agentprof.collector import spool_backlog

    st: dict = {"service": service.state()}
    st["disabled_after_crash_loop"] = paths.disabled_marker().exists()
    hb = paths.status_file()
    if hb.exists():
        try:
            st["collector"] = json.loads(hb.read_text())
        except ValueError:
            st["collector"] = None
    db = paths.db_path()
    st["db_path"] = str(db)
    st["db_size_mb"] = (
        round(
            sum(p.stat().st_size for p in db.parent.glob(db.name + "*") if p.is_file()) / 1024**2, 2
        )
        if db.exists()
        else None
    )
    st["spool_backlog_files"] = spool_backlog()
    c = st.get("collector") or {}
    running = st["service"].get("state") == "running" or _pid_alive(c.get("pid"))
    st["running"] = bool(running)
    if c.get("last_sample_utc"):
        st["last_sample_age_s"] = round(time.time() - clock.parse_utc(c["last_sample_utc"]), 1)
    if a.json:
        print(json.dumps(st, indent=2, default=str))
        return 0
    state = (
        "disabled (crash loop — run `agentprof start`)"
        if st["disabled_after_crash_loop"]
        else ("running" if running else "stopped")
    )
    print(f"collector: {state}")
    svc = st["service"]
    print(
        f"  LaunchAgent: installed={svc.get('installed')} loaded={svc.get('loaded')} state={svc.get('state', '—')} pid={svc.get('pid', '—')}"
    )
    if c:
        print(
            f"  started: {c.get('started_utc')} · cycles: {c.get('cycles')} · last sample age: {st.get('last_sample_age_s', '—')} s"
        )
        print(
            f"  self: cpu {c.get('self_cpu_percent')}% of one core since start · rss {round((c.get('self_rss_u64') or 0) / 1024**2, 1)} MB · last cycle {c.get('last_cycle_ms')} ms"
        )
        print(
            f"  docker: {c.get('docker_state')} (next poll {c.get('docker_next_poll_s')} s){' — ' + c['docker_last_error'] if c.get('docker_last_error') else ''}"
        )
    print(
        f"  db: {st['db_path']} ({st['db_size_mb'] if st['db_size_mb'] is not None else 'not created'} MB)"
    )
    print(f"  spool backlog: {st['spool_backlog_files']} file(s)")
    for line in _watch_lines(c.get("watch") or {}):
        print(line)
    for p in c.get("pileups") or []:
        print(
            f"  pile-up: {p.get('count')} {p.get('name')} processes (usually {p.get('baseline')}) "
            f"since {p.get('since_utc')}; commands in the collector log (component pileup)"
        )
    if c.get("disk"):
        print(_disk_line(c["disk"]))
    for line in _settings_lines(c.get("settings") or {}):
        print(line)
    for line in _steward_lines(c.get("steward")):
        print(line)
    if c and "attention" in c:
        att = [a.get("message") for a in c.get("attention") or [] if isinstance(a, dict)]
        print("  attention: " + ("; ".join(att) if att else "none (`agentprof watch` for detail)"))
    return 0


def _steward_lines(st: dict | None) -> list[str]:
    """``status`` lines for the steward (from the collector's status file)."""
    if not st:
        return []
    if st.get("off"):
        return ["  steward: OFF (`agentprof steward on` to resume)"]
    out = []
    fs = st.get("fseventsd") or {}
    if fs.get("mode") != "off":
        line = f"  steward: fseventsd restart {fs.get('mode')}"
        if fs.get("pressure_minutes"):
            line += f" · pressure {fs['pressure_minutes']} min"
        if fs.get("waiting"):
            line += f" · waiting: {fs['waiting']}"
        out.append(line)
    dc = st.get("docker_context") or {}
    if dc.get("mode") != "off" and dc.get("current"):
        line = f"  steward: docker context {dc.get('mode')} · on {dc['current']} (want {dc.get('want')})"
        if dc.get("waiting"):
            line += f" · waiting: {dc['waiting']}"
        out.append(line)
    cs = st.get("compiler_servers") or {}
    if cs.get("mode") not in (None, "off") and cs.get("servers"):
        line = f"  steward: compiler servers {cs.get('mode')} · {cs['servers']} running"
        if cs.get("idle_gb"):
            line += f", {cs['idle_gb']} GB idle"
        if cs.get("waiting"):
            line += f" · waiting: {cs['waiting']}"
        out.append(line)
    ht = st.get("hung_tests") or {}
    if ht.get("mode") not in (None, "off") and "runs" in ht:
        line = f"  steward: hung tests {ht.get('mode')} · {ht['runs']} test run(s)"
        if ht.get("orphaned"):
            line += f", {ht['orphaned']} orphaned"
        if ht.get("hung"):
            line += f", {ht['hung']} hung"
        if ht.get("waiting"):
            line += f" · waiting: {ht['waiting']}"
        out.append(line)
    box = st.get("docker_box") or {}
    if box.get("mode") not in (None, "off") and "answers" in box:
        state = "answers" if box["answers"] else f"NOT answering ({box.get('failed')} in a row)"
        chans = f" · {box['channels']} channels" if box.get("channels") is not None else ""
        out.append(f"  steward: docker box {box.get('mode')} · {state}{chans}")
    sp = st.get("spotlight") or {}
    for path, indexed in (sp.get("paths") or {}).items():
        if indexed:
            out.append(
                f"  steward: Spotlight is indexing {path}; add it in System Settings > "
                "Spotlight > Search Privacy"
            )
    return out


def _settings_lines(s: dict) -> list[str]:
    """``status`` lines for the settings file: errors and changes waiting for a restart."""
    out = []
    if s.get("error"):
        out.append(
            "  settings: config.toml NOT loaded (last good settings in force) — "
            "run `agentprof settings check`"
        )
    for p in s.get("problems") or []:
        out.append(f"  settings: {p}")
    if s.get("after_restart"):
        keys = ", ".join(s["after_restart"][:6]) + (" ..." if len(s["after_restart"]) > 6 else "")
        out.append(
            f"  settings: changed, waiting for a collector restart: {keys} "
            "(`agentprof stop && agentprof start`)"
        )
    return out


def _watch_lines(watch: dict) -> list[str]:
    """``status`` lines for watched daemons (from the collector's status file)."""
    out = []
    for name, w in sorted(watch.items()):
        if not w.get("seen"):
            out.append(
                f"  watch: {name} not seen above {w.get('floor_gb', 0.2)} GB "
                f"(warning at {w.get('warn_gb')} GB)"
            )
        elif w.get("over"):
            out.append(
                f"  watch: {name} {w.get('gb')} GB — OVER its {w.get('warn_gb')} GB warning line "
                f"since {w.get('since_utc')} (pid {w.get('pid')}); if apps hang, "
                f"`sudo killall {name}` is lighter than a reboot"
            )
        else:
            out.append(f"  watch: {name} {w.get('gb')} GB (warning at {w.get('warn_gb')} GB)")
    return out


def _disk_line(d: dict) -> str:
    """``status`` line for free disk space (from the collector's status file)."""
    lines = (
        f"warn <{d.get('warn_gb', 0):g}, clean <{d.get('clean_gb', 0):g}, "
        f"urgent <{d.get('urgent_gb', 0):g} GB"
    )
    if "free_gb" not in d:
        return f"  disk: not read yet ({lines})"
    level = d.get("level", "ok")
    head = f"  disk: {d['free_gb']:g} GB free of {d.get('total_gb', 0):g} GB"
    run = d.get("cleanup") or {}
    note = " · cleanup running" if run.get("running") else ""
    if level == "ok":
        return f"{head} ({lines}){note}"
    if level == "warn":
        action = "low"
    elif not d.get("auto_clean"):
        action = "run `agentprof cleanup` (automatic cleanup is off)"
    else:
        action = "caches cleared automatically"
    if level == "urgent" and d.get("worktrees_configured"):
        action += "; review old worktrees with `agentprof cleanup --worktrees`"
    return f"{head} — {level.upper()} since {d.get('since_utc')}: {action} ({lines}){note}"


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, ValueError):
        return False
    except PermissionError:
        return True


def cmd_note(a) -> int:
    from agentprof import notes

    try:
        job_id = notes.add(a.job_id, " ".join(a.text) if a.text else None, a.event)
    except notes.NoteError as exc:
        print(f"agentprof note: {exc}", file=sys.stderr)
        return 2
    if a.verbose:
        print(job_id)
    return 0


def cmd_backoff(a) -> int:
    """Print the retry advice for one refusal. Separate from `gate` so `gate` stays telemetry
    only, and a guard calling an agentprof without this command still records its refusal."""
    from agentprof import backoff

    session = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID") or None
    try:
        line = backoff.advice(a.reason, session)
    except Exception:
        line = backoff.DEFAULT_ADVICE
    if line:
        print(line)
    return 0


def cmd_gate(a) -> int:
    from agentprof import gates

    gates.record(
        reason=a.reason,
        category=a.category,
        running=a.running,
        limit=a.limit,
        session=a.session or None,
        cwd=a.cwd or None,
        source=a.source,
        decision=a.decision,
    )
    return 0  # never affects the caller


def cmd_report(a) -> int:
    from datetime import UTC, datetime

    from agentprof import config, paths
    from agentprof.analysis import report
    from agentprof.store import Store

    cfg = config.load()
    try:
        store = Store.open_readonly(paths.db_path())
    except FileNotFoundError:
        print("agentprof report: no database yet — run `agentprof start` first.", file=sys.stderr)
        return 1
    kind = "weekly" if a.weekly else "daily"
    try:
        rep = report.build(store.conn, cfg, kind=kind, since=a.since)
    finally:
        store.close()
    print(rep.markdown, end="")
    if a.out:
        out = a.out
    elif a.no_save:
        out = None
    else:
        out = paths.reports_dir() / f"{kind}-{datetime.now(UTC).strftime('%Y-%m-%dT%H%M')}.md"
    if out:
        from pathlib import Path

        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rep.markdown, encoding="utf-8")
        print(f"\n(report saved to {out})", file=sys.stderr)
    return 0


def cmd_incidents(a) -> int:
    import json
    from datetime import UTC, datetime, timedelta

    from agentprof import clock, config, paths
    from agentprof.analysis import incidents, report
    from agentprof.store import Store

    cfg = config.load()
    try:
        store = Store.open_readonly(paths.db_path())
    except FileNotFoundError:
        print(
            "agentprof incidents: no database yet — run `agentprof start` first.", file=sys.stderr
        )
        return 1
    now = datetime.now(UTC)
    if a.since:
        start = datetime.fromisoformat(a.since.replace("Z", "+00:00"))
        start = start if start.tzinfo else start.replace(tzinfo=UTC)
    else:
        start = now - timedelta(days=a.days)
    start_utc = clock.format_utc(int(start.timestamp() * 1e9))
    end_utc = clock.format_utc(int(now.timestamp() * 1e9))
    try:
        incs = incidents.load(store.conn, cfg, start_utc, end_utc)
        runs = incidents.load_runaways(store.conn, start_utc, end_utc)
    finally:
        store.close()
    if a.json:
        print(json.dumps({"incidents": incs, "runaways": runs}, indent=2, default=str))
    else:
        print(f"Window (UTC): {start_utc} → {end_utc}\n")
        print("\n".join(report._incidents_section(incs, runs, cfg)).rstrip())
    return 0


def cmd_export(a) -> int:
    from datetime import UTC, datetime
    from pathlib import Path

    from agentprof import config, export, paths
    from agentprof.store import Store

    if a.redacted is False:
        print(
            "agentprof export: unredacted export is not supported; exporting redacted.",
            file=sys.stderr,
        )
    cfg = config.load()
    try:
        store = Store.open_readonly(paths.db_path())
    except FileNotFoundError:
        print("agentprof export: no database yet.", file=sys.stderr)
        return 1
    out = (
        Path(a.out)
        if a.out
        else paths.home()
        / "exports"
        / f"agentprof-export-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}.zip"
    )
    try:
        manifest = export.export(store.conn, paths.db_path(), cfg, out, include_db=not a.no_db)
    finally:
        store.close()
    print(f"wrote {out} ({len(manifest['files'])} files, redacted)")
    return 0


def cmd_prune(a) -> int:
    import fcntl

    from agentprof import collector, config, paths
    from agentprof.store import Store

    cfg = config.load()
    paths.home().mkdir(parents=True, exist_ok=True)
    fd = os.open(paths.lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        req = paths.home() / "prune.request"
        req.write_text("now" if a.now else "debounced")
        print("collector is running (single writer); it will prune on its next cycle.")
        return 0
    try:
        if not paths.db_path().exists():
            print("nothing to prune (no database).")
            return 0
        store = Store.open(paths.db_path())
        try:
            from agentprof.ingest import Ingester

            stats = collector.prune(store, cfg, ingester=Ingester(store, paths.spool_dir()))
        finally:
            store.close()
        print("pruned: " + ", ".join(f"{k}={v}" for k, v in stats.items() if v))
        return 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def cmd_cleanup(a) -> int:
    import json

    from agentprof import cleanup, cleanup_ipc, clock, config
    from agentprof.notify import notify_macos
    from agentprof.sampler.diskwatch import GIB, read_disk

    cfg = config.load().disk

    def gb(n: int) -> str:
        return f"{n / GIB:.1f} GB"

    try:
        with cleanup_ipc.CleanupLock():
            if a.auto:
                summary = cleanup.run_auto(
                    cfg, a.level, run_id=a.run_id, notify=notify_macos if cfg.notify else None
                )
                print(json.dumps(summary))
                return 0
            if a.worktrees:
                return _cleanup_worktrees(cfg, a, gb)
            print(f"free: {gb(read_disk(cfg.path).free_u64)}")
            results = cleanup.run_cache_steps(cfg.path, dry_run=a.dry_run)
            if a.json:
                print(json.dumps([r.as_dict() for r in results], indent=2))
                return 0
            for r in results:
                extra = f" — freed about {gb(r.freed_u64)}" if r.status == "done" else ""
                detail = f" ({r.detail})" if r.detail else ""
                print(f"  {r.status:<16} {r.label}{extra}{detail}")
            if not a.dry_run:
                total = sum(r.freed_u64 for r in results)
                print(f"freed about {gb(total)}; free now {gb(read_disk(cfg.path).free_u64)}")
            if cfg.worktree_roots:
                print("old worktrees: `agentprof cleanup --worktrees --dry-run` lists them")
            return 0
    except cleanup_ipc.Locked as exc:
        if a.auto and a.run_id:  # tell the collector, which is waiting for this run's summary
            cleanup_ipc.write_inbox(
                {"id": a.run_id, "level": a.level, "started_utc": clock.utc_now(),
                 "error": "another cleanup was running"}
            )  # fmt: skip
        print(f"agentprof: {exc}")
        return 1


def _cleanup_worktrees(cfg, a, gb) -> int:
    import json

    from agentprof import cleanup

    if not cfg.worktree_roots:
        print("no [disk] worktree_roots configured; nothing to list.")
        return 0
    found = cleanup.find_worktrees(cfg)
    cands = [w for w in found if not w.reasons]
    if a.json:
        print(json.dumps([w.as_dict() for w in found], indent=2))
        return 0
    held: dict[str, int] = {}
    for w in found:
        for r in w.reasons:
            key = r.split(":")[0] if r.startswith("ignored files") else r
            key = "unpushed commits" if key.endswith("unpushed commit(s)") else key
            held[key] = held.get(key, 0) + 1
    print(f"{len(found)} worktree(s) under {', '.join(cfg.worktree_roots)}")
    if held:
        print("  kept: " + ", ".join(f"{n} {k}" for k, n in sorted(held.items())))
    if not cands:
        print("no worktrees can be removed.")
        return 0
    print(f"{len(cands)} can be removed ({gb(sum(w.size_u64 for w in cands))}):")
    for w in sorted(cands, key=lambda w: -w.size_u64):
        print(
            f"  {w.name:<40} {gb(w.size_u64):>9}  last activity {w.last_activity_utc[:10]}  {w.branch}"
        )
    print(
        "  (in use = a process or Claude Code session working there; an editor window or a "
        "Docker bind mount is not detected)"
    )
    if a.dry_run:
        return 0
    if not a.yes:
        try:
            answer = input(
                f"Remove these {len(cands)} worktrees? Branches and commits stay. [y/N] "
            )
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing removed.")
            return 0
    results = cleanup.remove_worktrees(cfg, [w.path for w in cands])
    removed = [r for r in results if r["status"] == "removed"]
    for r in results:
        if r["status"] != "removed":
            print(f"  {r['status']}: {r['name']} ({r.get('detail', '')})")
    print(f"removed {len(removed)} worktree(s), about {gb(sum(r['freed_u64'] for r in removed))}")
    return 0


def cmd_uninstall(a) -> int:
    from agentprof import service

    if a.purge:
        try:
            answer = input('This deletes all agentprof data. Type "purge" to confirm: ')
        except EOFError:
            answer = ""
        if answer.strip() != "purge":
            print("aborted; nothing deleted.")
            return 1
    for msg in service.uninstall(purge=a.purge):
        print(msg)
    return 0


def cmd_config(a) -> int:
    from agentprof import config, paths

    if a.init:
        p = config.write_default()
        print(f"config at {p}")
        return 0
    import json

    cfg = config.load()
    print(f"# config file: {cfg.source or str(paths.config_path()) + ' (not present; defaults)'}")
    print(f"# data home:   {paths.home()}")
    print(json.dumps(cfg.to_dict(), indent=2, sort_keys=True))
    return 0


def cmd_settings(a) -> int:
    import json

    from agentprof import paths, settings

    words = list(a.words)
    a.action = words.pop(0) if words and words[0] in ("list", "get", "set", "check") else "list"
    if len(words) > (2 if a.action == "set" else 1) or (a.action == "check" and words):
        print("usage: agentprof settings [list] [FILTER] | get KEY | set KEY VALUE | check",
              file=sys.stderr)  # fmt: skip
        return 2
    a.key = words[0] if words else None
    a.value = words[1] if len(words) > 1 else None
    if a.action == "set":
        if not a.key or a.value is None:
            print("usage: agentprof settings set <key> <value>", file=sys.stderr)
            return 2
        try:
            r = settings.set_value(a.key, a.value)
        except settings.SettingsError as exc:
            print(f"not changed: {exc}", file=sys.stderr)
            return 1
        print(f"{r['key']}: {settings.display(r['old'])} -> {settings.display(r['new'])}")
        if r["backup"]:
            print(f"  previous file kept as {r['backup']}")
        print(
            "  the running collector applies this within one cycle"
            if r["live"]
            else "  takes effect when the collector restarts (`agentprof stop && agentprof start`)"
        )
        return 0
    if a.action == "check":
        problems = settings.check()
        for line in problems:
            print(line)
        if not problems:
            print(f"{paths.config_path()}: no problems")
        return 1 if problems else 0
    rows = settings.describe()
    if a.action == "get":
        if not a.key:
            print("usage: agentprof settings get <key>", file=sys.stderr)
            return 2
        rows = [r for r in rows if r["key"] == a.key]
        if not rows:
            print(f"no setting called {a.key}", file=sys.stderr)
            return 1
    elif a.key:  # `agentprof settings disk` lists one section (or any keys containing the text)
        rows = [r for r in rows if a.key in r["key"]]
    if a.changed:
        rows = [r for r in rows if r["changed"]]
    if a.json:
        print(json.dumps(rows, indent=2, default=str))
        return 0
    print(f"# settings file: {paths.config_path()}")
    error = settings.read_toml(paths.config_path())[1]
    if error:
        print(f"# {error}\n# showing the defaults; fix the file (`agentprof settings check`)")
    section = None
    for r in rows:
        sec = r["key"].rsplit(".", 1)[0]
        if sec != section:
            section = sec
            print(f"\n[{sec}]")
        value = settings.display(r["value"])
        mark = f"  (default {settings.display(r['default'])})" if r["changed"] else ""
        help_text = f"  # {r['help']}" if r["help"] else ""
        print(f"  {r['key'].rsplit('.', 1)[1]} = {value}{mark}{help_text}")
    return 0


def cmd_steward(a) -> int:
    import json

    from agentprof import config, steward

    if a.action == "off":
        steward.off_file().parent.mkdir(parents=True, exist_ok=True)
        steward.off_file().write_text("off\n")
        print(f"steward off: agentprof takes no actions until `agentprof steward on` "
              f"({steward.off_file()})")  # fmt: skip
        return 0
    if a.action == "on":
        steward.off_file().unlink(missing_ok=True)
        print("steward on: each action follows its mode in `agentprof settings steward`")
        return 0
    cfg, error = config.load_safe()
    st = cfg.steward
    rows = {
        "off": steward.is_off(),
        "fseventsd": st.fseventsd.mode,
        "docker_context": st.docker_context.mode,
        "spotlight": st.spotlight.mode,
    }
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    if error:
        print(f"warning: {error} (showing defaults)")
    print("steward: " + ("OFF (`agentprof steward on` to resume)" if rows["off"] else "on"))
    print(f"  fseventsd restart: {st.fseventsd.mode} (over {st.fseventsd.over_gb:g} GB after "
          f"{st.fseventsd.pressure_minutes:g} min of memory pressure)")  # fmt: skip
    print(f"  docker context:    {st.docker_context.mode} (keep on {st.docker_context.context})")
    print(
        f"  spotlight check:   {st.spotlight.mode} ({', '.join(st.spotlight.exclude) or 'no folders'})"
    )
    print("  change with `agentprof settings set steward.<action>.mode on|dry-run|off`")
    return 0


def cmd_actions(a) -> int:
    import json
    import time

    from agentprof import clock, paths
    from agentprof.store import Store

    db = paths.db_path()
    if not db.exists():
        print("no database yet", file=sys.stderr)
        return 1
    store = Store.open_readonly(db)
    try:
        rows = store.actions_since(clock.utc_from_epoch(time.time() - a.days * 86400))
    finally:
        store.close()
    out = [
        {
            "ts_utc": r["ts_utc"], "run_id": r["run_id"], "name": r["name"],
            "target": r["target"], "mode": r["mode"], "outcome": r["outcome"],
            "duration_ms": r["duration_ms"],
            "reason": json.loads(r["reason_json"] or "{}"),
            "result": json.loads(r["result_json"] or "{}"),
        }
        for r in rows
    ]  # fmt: skip
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    if not out:
        print(f"no steward actions in the last {a.days:g} day(s)")
        return 0
    for r in out:
        why = ", ".join(f"{k} {v}" for k, v in r["reason"].items() if v not in (None, ""))
        target = f" [{r['target']}]" if r["target"] else ""
        print(
            f"{r['ts_utc'][:19]}  {r['name']:<18} {r['outcome']:<12} ({r['mode']}){target}  {why}"
        )
    return 0


def cmd_watch(a) -> int:
    """Exit 0: all clear; 1: something needs a person; 2: the check itself failed."""
    import json
    import time

    from agentprof import config, paths, watchreport
    from agentprof.store import Store

    if not a.minutes > 0:
        print("--minutes must be more than 0", file=sys.stderr)
        return 2
    db = paths.db_path()
    if not db.exists():
        print("no database yet: start the collector with `agentprof start`", file=sys.stderr)
        return 2
    try:
        store = Store.open_readonly(db)
        try:
            summary = watchreport.gather(config.load_safe()[0], store, time.time() - a.minutes * 60)
        finally:
            store.close()
    except Exception as exc:
        print(f"agentprof watch failed: {exc!r}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, default=str) if a.json else watchreport.render(summary))
    return 1 if summary["attention"] else 0


def cmd_roles(a) -> int:
    """`agentprof roles`: the role of every running process (process-roles plan, phase 1)."""
    import json

    from agentprof import config, roles

    clf = roles.classifier_from_config(config.load_safe()[0])
    words = list(a.words)
    if words and words[0] == "explain":
        target = words[1:]
        if len(target) == 1 and target[0].isdigit():
            import psutil

            try:
                proc = psutil.Process(int(target[0]))
                argv, name = proc.cmdline(), proc.name()
            except (psutil.Error, OSError) as exc:
                print(f"cannot read process {target[0]}: {exc}", file=sys.stderr)
                return 1
        elif target:
            argv, name = target, None
        else:
            print("usage: agentprof roles explain <pid> | -- <command ...>", file=sys.stderr)
            return 2
        out = roles.explain(clf, argv, name)
        if len(target) == 1 and target[0].isdigit():
            # A live process may inherit its role from an ancestor (a test run's workers).
            row = next((r for r in roles.scan(clf) if r["pid"] == int(target[0])), None)
            if row and row["rule"].startswith("inherited:"):
                out.update(own_role=out["role"], role=row["role"], ecosystem=row["ecosystem"],
                           rule=row["rule"])  # fmt: skip
        if a.json:
            print(json.dumps(out, indent=2))
            return 0
        print(f"role: {out['role']}" + (f" ({out['ecosystem']})" if out["ecosystem"] else ""))
        print(f"  program: {out['program']}  subcommand: {out['subcommand'] or '-'}")
        if out["looked_through"]:
            print(f"  looked through: {', '.join(out['looked_through'])}")
        print(f"  rule: {out['rule']}")
        if "own_role" in out:
            print(f"  (on its own it would be {out['own_role']}; it inherits from its ancestor)")
        return 0
    if words:
        print("usage: agentprof roles [--all] [--json] | roles explain <pid> | -- <command>",
              file=sys.stderr)  # fmt: skip
        return 2
    rows = roles.scan(clf)
    if a.json:
        print(json.dumps(rows if a.all else roles.summarize(rows), indent=2))
        return 0
    gib = 1024**3
    if a.all:
        for r in sorted(rows, key=lambda r: (r["role"], -r["bytes"])):
            if r["role"] == "other" and r["bytes"] < 200 * 1024**2:
                continue
            eco = f"/{r['ecosystem']}" if r["ecosystem"] else ""
            print(
                f"{r['role'] + eco:<26} {r['bytes'] / gib:6.2f} GB  {r['pid']:>6}  {r['program']}"
            )
        return 0
    print(f"{'role':<16} {'procs':>5} {'groups':>6} {'memory':>9}  ecosystems / biggest programs")
    for s in roles.summarize(rows):
        ecos = ", ".join(
            f"{k} {v}" for k, v in sorted(s["ecosystems"].items(), key=lambda kv: -kv[1])
        )
        top = sorted(s["programs"].items(), key=lambda kv: -kv[1])[:3]
        progs = ", ".join(f"{k} {v / gib:.1f} GB" for k, v in top)
        detail = "; ".join(x for x in (ecos, progs) if x)
        print(
            f"{s['role']:<16} {s['processes']:>5} {s['groups']:>6} {s['bytes'] / gib:7.1f} GB  {detail}"
        )
    return 0


# ---------------------------------------------------------------------------- parser
def build_parser():
    import argparse

    from agentprof import __version__

    p = argparse.ArgumentParser(
        prog="agentprof",
        description=(
            "Local profiling toolkit. It observes; its few actions are clearing rebuildable "
            "caches when the disk runs low and the steward's (`agentprof steward`), each "
            "with a mode, a cooldown and a record (`agentprof actions`)."
        ),
    )
    p.add_argument("--version", action="version", version=f"agentprof {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("doctor", help="read-only environment inventory")
    s.add_argument("--json", action="store_true")
    s.add_argument("--overhead", action="store_true", help="measure collector + wrapper overhead")
    s.add_argument("--seconds", type=float, default=60.0, help="overhead run length (default 60)")
    s.add_argument("--wrapper-runs", type=int, default=200)
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("start", help="install (if needed) and start the collector LaunchAgent")
    s.add_argument("--foreground", action="store_true", help="run the collector in this terminal")
    s.add_argument("--duration", type=float, default=None, help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("stop", help="stop the collector (spool keeps accumulating)")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("status", help="collector state")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("run", help="wrap a command: agentprof run [--category X] -- <cmd>")
    s.add_argument("--category")
    s.add_argument("--repo")
    s.add_argument("--new-job", action="store_true")
    s.add_argument("command", nargs=argparse.REMAINDER)

    s = sub.add_parser("note", help="attach a note or manual event (e.g. granted) to a job")
    s.add_argument("--event", choices=["note", "granted"], default="note")
    s.add_argument("--verbose", "-v", action="store_true", help="print the resolved job id")
    s.add_argument("job_id", nargs="?", help="job id (default: $AGENTPROF_JOB_ID or best match)")
    s.add_argument("text", nargs="*")
    s.set_defaults(func=cmd_note)

    s = sub.add_parser("gate", help="record a limiter rejection (called by the pytest guard hook)")
    s.add_argument(
        "--reason", default="concurrency", help="concurrency | workers | coverage | other"
    )
    s.add_argument("--category", default="pytest")
    s.add_argument("--running", type=int)
    s.add_argument("--limit", type=int)
    s.add_argument("--session", help="Claude Code session id (hashed before storage)")
    s.add_argument("--cwd", help="working directory (hashed before storage)")
    s.add_argument("--source", default="pytest-guard")
    s.add_argument(
        "--decision", default="rejected", help="rejected | warned (a warning refuses nothing)"
    )
    s.set_defaults(func=cmd_gate)

    s = sub.add_parser(
        "backoff",
        help="print how long a refused session should wait before retrying (called by the guards)",
    )
    s.add_argument("--reason", default="concurrency", help="the refusal's reason, as for `gate`")
    s.add_argument("--session", help="Claude Code session id (hashed before storage)")
    s.set_defaults(func=cmd_backoff)

    s = sub.add_parser("report", help="Markdown report to stdout and reports/")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--daily", action="store_true")
    g.add_argument("--weekly", action="store_true")
    s.add_argument("--since", help="ISO-8601 start (UTC if no offset)")
    s.add_argument("--out", help="write the report to this file")
    s.add_argument("--no-save", action="store_true", help="print only; do not save under reports/")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("incidents", help="memory-pressure incidents and runaway process groups")
    s.add_argument("--since", help="ISO-8601 start (UTC if no offset)")
    s.add_argument("--days", type=float, default=7.0, help="look back this many days (default 7)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_incidents)

    s = sub.add_parser("export", help="redacted zip of reports, aggregates and a scrubbed DB copy")
    s.add_argument("--redacted", action=argparse.BooleanOptionalAction, default=True)
    s.add_argument("--out")
    s.add_argument("--no-db", action="store_true", help="omit the scrubbed SQLite copy")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("prune", help="apply retention and size caps")
    s.add_argument("--now", action="store_true")
    s.set_defaults(func=cmd_prune)

    s = sub.add_parser(
        "cleanup",
        help="free disk space: clear caches that rebuild themselves; --worktrees for old worktrees",
    )
    s.add_argument("--dry-run", action="store_true", help="show what would run; change nothing")
    s.add_argument(
        "--worktrees",
        action="store_true",
        help="list old, clean, fully pushed worktrees under [disk] worktree_roots and offer to remove them",
    )
    s.add_argument("--yes", action="store_true", help="with --worktrees: do not ask")
    s.add_argument("--json", action="store_true")
    s.add_argument(
        "--auto", action="store_true", help=argparse.SUPPRESS
    )  # started by the collector
    s.add_argument("--level", choices=["clean", "urgent"], default="clean", help=argparse.SUPPRESS)
    s.add_argument("--run-id", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_cleanup)

    s = sub.add_parser(
        "uninstall", help="stop and remove the LaunchAgent (data kept unless --purge)"
    )
    s.add_argument("--purge", action="store_true")
    s.set_defaults(func=cmd_uninstall)

    s = sub.add_parser(
        "settings",
        help="list, change or check settings: `settings`, `settings set disk.warn_gb 80`",
    )
    s.add_argument(
        "words",
        nargs="*",
        metavar="ARGS",
        help="[list] [FILTER] | get KEY | set KEY VALUE | check (KEY is dotted: disk.warn_gb)",
    )
    s.add_argument("--changed", action="store_true", help="only settings not at their default")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_settings)

    s = sub.add_parser("steward", help="actions agentprof takes on its own: status, on, off")
    s.add_argument("action", nargs="?", default="status", choices=["status", "on", "off"])
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_steward)

    s = sub.add_parser("actions", help="what the steward did (or would do, in dry-run)")
    s.add_argument("--days", type=float, default=7.0)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_actions)

    s = sub.add_parser(
        "watch", help="machine health summary: memory, disk, incidents, guards, docker, steward"
    )
    s.add_argument("--minutes", type=float, default=30.0, help="look back this far (default 30)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser(
        "roles", help="role of every running process (test-run, compile, build-server, ...)"
    )
    s.add_argument("words", nargs="*", metavar="ARGS",
                   help="explain <pid> | explain -- <command ...>")  # fmt: skip
    s.add_argument("--all", action="store_true", help="list processes, not a summary")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_roles)

    s = sub.add_parser("config", help="show effective configuration")
    s.add_argument("--init", action="store_true", help="write a default config.toml if missing")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("collect", help=argparse.SUPPRESS)
    s.add_argument("--duration", type=float, default=None)
    s.add_argument("--max-cycles", type=int, default=None)
    s.set_defaults(func=cmd_collect)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "run":
        return _run_fast(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    import tomllib

    try:
        return int(args.func(args) or 0)
    except tomllib.TOMLDecodeError as exc:
        from agentprof import paths

        print(
            f"agentprof: {paths.config_path()} is not valid TOML ({exc}); "
            "fix it (see `agentprof settings check`)",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
