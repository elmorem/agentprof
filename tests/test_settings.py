"""Settings: registry, changing one value in place, checking the file, guards.env, live reload."""

from __future__ import annotations

import json
import os

import pytest

from agentprof import config, paths, settings
from agentprof.collector import Collector
from helpers import ap


def _lines(key_leaf: str) -> list[str]:
    return [
        ln for ln in paths.config_path().read_text().splitlines() if ln.startswith(key_leaf + " ")
    ]


# ------------------------------------------------------------------------------------ registry
def test_registry_names_every_section_and_carries_the_default_file_comments():
    reg = settings.registry()
    assert reg["disk.warn_gb"].default == 100.0
    assert reg["collect.interesting.min_rss_mb"].section == "collect.interesting"
    assert reg["guards.build_max_dotnet"].help.startswith("build-guard")
    assert {k.split(".")[0] for k in reg} == set(config.SECTIONS)
    assert reg["guards.memcap_cap_gb"].live and not reg["disk.warn_gb"].live


def test_describe_marks_changed_values_and_where_they_come_from(write_config):
    write_config("[disk]\nwarn_gb = 80.0\n")
    rows = {r["key"]: r for r in settings.describe()}
    assert rows["disk.warn_gb"]["changed"] and rows["disk.warn_gb"]["in_file"]
    assert rows["disk.clean_gb"]["in_file"] is False and not rows["disk.clean_gb"]["changed"]


# ------------------------------------------------------------------------------------ set
def test_set_creates_the_file_from_the_defaults_when_missing():
    r = settings.set_value("guards.build_max_dotnet", "2")
    assert (r["old"], r["new"], r["backup"], r["live"]) == (3, 2, None, True)
    text = paths.config_path().read_text()
    assert "[collect]" in text and "# build-guard" in _lines("build_max_dotnet")[0]
    assert config.load().guards.build_max_dotnet == 2


def test_set_replaces_only_the_value_and_keeps_the_comment_column(write_config):
    write_config("[disk]\nwarn_gb = 100.0      # under this: warn\nclean_gb = 50.0\n")
    settings.set_value("disk.warn_gb", "80")
    assert _lines("warn_gb") == ["warn_gb = 80.0       # under this: warn"]
    assert _lines("clean_gb") == ["clean_gb = 50.0"]


def test_set_adds_a_missing_key_or_section(write_config):
    write_config("[disk]\nwarn_gb = 100.0\n\n[report]\ndaily_hour_local = 7\n")
    settings.set_value("disk.clean_gb", "40")
    settings.set_value("guards.grep_max_mb", "1024")
    cfg = config.load()
    assert (cfg.disk.clean_gb, cfg.guards.grep_max_mb, cfg.report.daily_hour_local) == (
        40.0,
        1024,
        7,
    )
    text = paths.config_path().read_text()
    assert text.index("clean_gb") < text.index("[report]")  # inside its own section


def test_set_keeps_a_hash_inside_a_quoted_value(write_config):
    write_config('[disk]\npath = "~/a#b"   # where\n')
    settings.set_value("disk.interval_s", "30")
    assert config.load().disk.path == "~/a#b"
    settings.set_value("disk.path", '"~/c#d"')
    assert config.load().disk.path == "~/c#d" and _lines("path")[0].endswith("# where")


def test_set_understands_on_off_lists_and_tables():
    settings.set_value("disk.auto_clean", "off")
    settings.set_value("disk.worktree_roots", '["~/x", "~/y"]')
    settings.set_value("watch.daemons", "{ fseventsd = 4.0, mds_stores = 6 }")
    cfg = config.load()
    assert cfg.disk.auto_clean is False
    assert cfg.disk.worktree_roots == ["~/x", "~/y"]
    assert cfg.watch.daemons == {"fseventsd": 4.0, "mds_stores": 6.0}


@pytest.mark.parametrize(
    ("key", "raw", "says"),
    [
        ("guards.build_max_dotnet", "2.5", "whole number"),
        ("guards.build_max_dotnet", "0", "not a valid value"),
        ("disk.warn_gb", "10", "not a valid value"),  # must stay above clean_gb
        ("disk.auto_clean", "maybe", "true or false"),
        ("nope.key", "1", "no setting called nope.key"),
        ("warn_gb", "1", "did you mean disk.warn_gb"),
    ],
)
def test_set_refuses_bad_values_and_leaves_the_file_alone(write_config, key, raw, says):
    p = write_config("[disk]\nwarn_gb = 100.0  # keep\n")
    before = p.read_text()
    with pytest.raises(settings.SettingsError, match=says):
        settings.set_value(key, raw)
    assert p.read_text() == before
    assert not list(p.parent.glob(settings.BACKUP_PREFIX + "*"))


def test_set_refuses_while_the_file_does_not_parse(write_config):
    write_config("[disk\nwarn_gb = 1\n")
    with pytest.raises(settings.SettingsError, match="not valid TOML"):
        settings.set_value("disk.warn_gb", "90")


def test_backups_are_dated_and_capped(write_config, monkeypatch):
    p = write_config("[disk]\nwarn_gb = 100.0\n")
    monkeypatch.setattr(settings, "BACKUPS_KEPT", 3)
    for gb in (90, 91, 92, 93, 94):
        r = settings.set_value("disk.warn_gb", str(gb))
        assert r["backup"].name.startswith(settings.BACKUP_PREFIX)
    backups = sorted(p.parent.glob(settings.BACKUP_PREFIX + "*"))
    assert len(backups) == 3
    assert "warn_gb = 93.0" in backups[-1].read_text()


def test_set_keeps_the_file_mode(write_config):
    p = write_config("[disk]\nwarn_gb = 100.0\n")
    os.chmod(p, 0o600)
    settings.set_value("disk.warn_gb", "90")
    assert p.stat().st_mode & 0o777 == 0o600


# ------------------------------------------------------------------------------------ check
def test_check_reports_unknown_names_and_values_replaced_by_defaults(write_config):
    write_config(
        "[disk]\nwarn_gb = 100.0\nwarn_gbb = 3\n\n[guards]\nbuild_max_node = -1\n\n"
        "[bogus]\nx = 1\n\n[outcome]\ninfra_exit_codes = [126]\n"
    )
    problems = settings.check()
    assert "disk.warn_gbb: unknown setting (ignored)" in problems
    assert "[bogus]: unknown section (ignored)" in problems
    assert "guards.build_max_node: -1 is not valid here; using 4 instead" in problems
    assert len(problems) == 3


def test_check_is_clean_for_the_default_file_and_reports_parse_errors(write_config):
    config.write_default()
    assert settings.check() == []
    write_config("[disk\n")
    (only,) = settings.check()
    assert "not valid TOML" in only


# ------------------------------------------------------------------------------------ validation
@pytest.mark.parametrize(
    ("toml", "field", "expected"),
    [
        ("[guards]\nbuild_max_dotnet = 0\n", "build_max_dotnet", 3),
        ("[guards]\nbuild_max_dotnet = 2.0\n", "build_max_dotnet", 2),
        ('[guards]\ngrep_max_mb = "big"\n', "grep_max_mb", 2048),
        ("[guards]\nmemcap_cap_gb = 6\n", "memcap_cap_gb", 16.0),  # below the pressure cap
        ("[guards]\nmemcap_cap_gb = 12.5\n", "memcap_cap_gb", 12.5),
    ],
)
def test_guard_values_fail_closed_to_defaults(write_config, toml, field, expected):
    write_config(toml)
    assert getattr(config.load().guards, field) == expected


def test_limiter_counts_must_be_positive_whole_numbers(write_config):
    write_config("[limiter]\nmax_runs = 0\nmax_workers = 1.5\n")
    lim = config.load().limiter
    assert (lim.max_runs, lim.max_workers) == (8, 2)


# ------------------------------------------------------------------------------------ guards.env
def test_guards_env_has_every_guard_value_as_plain_lines(write_config):
    write_config("[limiter]\nmax_runs = 6\n[guards]\nmemcap_pressure_cap_gb = 7.5\n")
    assert settings.write_guards_env(config.load()) == "written"
    env = dict(
        ln.split("=", 1)
        for ln in settings.guards_env_path().read_text().splitlines()
        if ln and not ln.startswith("#")
    )
    assert set(env) == set(config.GUARD_ENV)
    assert env["PYTEST_MAX_RUNS"] == "6" and env["MEMCAP_PRESSURE_CAP_GB"] == "7.5"
    assert env["MEMCAP_CAP_GB"] == "16" and env["GREP_GUARD_MAX_MB"] == "2048"
    assert settings.write_guards_env(config.load()) == "unchanged"  # not rewritten
    assert settings.guards_env_path().read_text().startswith("# format: 1\n")
    assert settings.guards_env_path().stat().st_mode & 0o777 == 0o644


def test_set_rewrites_guards_env():
    settings.set_value("guards.build_max_node", "2")
    assert "BUILD_MAX_NODE=2" in settings.guards_env_path().read_text().splitlines()


# ------------------------------------------------------------------------------------ collector
# Collector tests keep Docker polling and the disk watch off through the file itself, so a
# reload compares like with like.
BASE = "[collect]\ndocker_enabled = false\n"


def _collector() -> tuple[Collector, list]:
    c = Collector(config.load())
    c.open()
    sent: list = []
    c.settings_notify_fn = lambda t, m: sent.append((t, m))
    return c, sent


def _settings_log(c: Collector) -> list[tuple[str, str, dict]]:
    assert c.store is not None
    return [
        (row[0], row[1], json.loads(row[2]) if row[2] else {})
        for row in c.store.conn.execute(
            "SELECT level, message, detail_json FROM collector_log "
            "WHERE component='settings' ORDER BY id"
        )
    ]


def _touch(p, text: str) -> None:
    p.write_text(text)
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))  # a visibly newer file


def test_collector_writes_guards_env_at_start(write_config):
    write_config(BASE + "[guards]\nbuild_max_dotnet = 2\n")
    c, _ = _collector()
    try:
        assert "BUILD_MAX_DOTNET=2" in settings.guards_env_path().read_text()
        level, msg, detail = _settings_log(c)[0]
        assert (level, msg) == ("warn", "guard limits differ from the guards' defaults")
        assert detail["differ"] == {"BUILD_MAX_DOTNET": ["2", "3"]}
        assert detail["guards_env"] == "written"
    finally:
        c.close()


def test_collector_applies_live_sections_and_lists_the_rest_for_restart(write_config):
    p = write_config(
        BASE + "[guards]\nbuild_max_dotnet = 3\n[disk]\nenabled = false\nwarn_gb = 100.0\n"
    )
    c, sent = _collector()
    try:
        c.cycle()
        assert [m for _, m, _ in _settings_log(c)] == ["guard limits"]  # no change, no reload
        _touch(
            p, BASE + "[guards]\nbuild_max_dotnet = 2\n[disk]\nenabled = false\nwarn_gb = 80.0\n"
        )
        c.cycle()
        assert c.cfg.guards.build_max_dotnet == 2  # applied
        assert c.cfg.disk.warn_gb == 100.0  # waits for a restart
        level, msg, detail = _settings_log(c)[-1]
        assert (level, msg) == ("info", "settings reloaded")
        assert detail["applied"] == ["guards.build_max_dotnet"]
        assert detail["after_restart"] == ["disk.warn_gb"]
        assert "BUILD_MAX_DOTNET=2" in settings.guards_env_path().read_text()
        status = json.loads(paths.status_file().read_text())["settings"]
        assert status["after_restart"] == ["disk.warn_gb"] and status["error"] is None
        # Reverting the change clears the restart list.
        _touch(
            p, BASE + "[guards]\nbuild_max_dotnet = 2\n[disk]\nenabled = false\nwarn_gb = 100.0\n"
        )
        c.cycle()
        assert c.settings_status["after_restart"] == []
        assert sent == []
    finally:
        c.close()


def test_collector_keeps_the_last_good_settings_when_the_file_breaks(write_config):
    p = write_config(BASE + "[guards]\nbuild_max_dotnet = 2\n")
    c, sent = _collector()
    try:
        _touch(p, BASE + "[guards\nbuild_max_dotnet = 1\n")
        c.cycle()
        c.cycle()  # same broken file: one log line, one banner
        assert c.cfg.guards.build_max_dotnet == 2
        errors = [e for e in _settings_log(c) if e[0] == "error"]
        assert len(errors) == 1 and len(sent) == 1
        assert c.settings_status["error"]
        out = ap("status").stdout
        assert "config.toml NOT loaded" in out
        _touch(p, BASE + "[guards]\nbuild_max_dotnet = 1\n")
        c.cycle()
        assert c.cfg.guards.build_max_dotnet == 1 and c.settings_status["error"] is None
    finally:
        c.close()


def test_collector_reports_invalid_values_after_a_reload(write_config):
    p = write_config(BASE + "[guards]\nbuild_max_dotnet = 2\n")
    c, _ = _collector()
    try:
        _touch(p, BASE + "[guards]\nbuild_max_dotnet = -5\n")
        c.cycle()
        level, _, detail = _settings_log(c)[-1]
        assert level == "warn"
        assert detail["problems"] == [
            "guards.build_max_dotnet: -5 is not valid here; using 3 instead"
        ]
        assert c.cfg.guards.build_max_dotnet == 3
    finally:
        c.close()


# ------------------------------------------------------------------------------------ cli
def test_cli_settings_list_get_set_check(write_config):
    r = ap("settings", "set", "guards.build_max_node", "3")
    assert r.returncode == 0 and "guards.build_max_node: 4 -> 3" in r.stdout
    assert "applies" in r.stdout
    r = ap("settings", "set", "disk.warn_gb", "90")
    assert "takes effect when the collector restarts" in r.stdout
    r = ap("settings", "--changed")
    assert "build_max_node = 3  (default 4)" in r.stdout and "warn_gb = 90.0" in r.stdout
    assert "clean_gb" not in r.stdout
    rows = json.loads(ap("settings", "get", "disk.warn_gb", "--json").stdout)
    assert rows[0]["value"] == 90.0 and rows[0]["default"] == 100.0
    assert "[guards]" in ap("settings", "guards").stdout
    assert ap("settings", "check").returncode == 0
    r = ap("settings", "set", "guards.build_max_node", "zero")
    assert r.returncode == 1 and "not changed" in r.stderr
    assert ap("settings", "set", "a", "b", "c").returncode == 2


# ------------------------------------------------------------------------------------ review fixes
def test_a_reload_that_fails_costs_the_reload_not_the_cycle(write_config, monkeypatch):
    p = write_config(BASE + "[guards]\nbuild_max_dotnet = 2\n")
    c, _ = _collector()
    try:
        monkeypatch.setattr(settings, "flat", lambda _cfg: 1 / 0)
        _touch(p, BASE + "[guards]\nbuild_max_dotnet = 1\n")
        cycles = c.cycles
        c.cycle()  # must not raise
        assert c.cycles == cycles + 1
        assert c.settings_status["error"].startswith("reload failed")
        assert _settings_log(c)[-1][:2] == ("error", "settings reload failed")
        assert json.loads(paths.status_file().read_text())["settings"]["error"]
    finally:
        c.close()


def test_a_scalar_where_a_table_belongs_is_ignored(write_config):
    write_config("[collect]\ninteresting = 5\n")
    cfg = config.load()
    assert cfg.collect.interesting.min_rss_mb == 200.0
    settings.flat(cfg)  # no AttributeError
    assert "collect.interesting: unknown setting (ignored)" in settings.check()


@pytest.mark.parametrize(
    ("toml", "field", "expected"),
    [
        ("[guards]\nmemcap_cap_gb = inf\n", "memcap_cap_gb", 16.0),
        ("[guards]\nmemcap_pressure_cap_gb = nan\n", "memcap_pressure_cap_gb", 8.0),
        ("[guards]\nbuild_max_node = 1e30\n", "build_max_node", 4),
        ("[guards]\nbuild_max_node = true\n", "build_max_node", 4),
    ],
)
def test_non_finite_huge_and_boolean_limits_fall_back(write_config, toml, field, expected):
    write_config(toml)
    cfg = config.load()
    assert getattr(cfg.guards, field) == expected
    assert "inf" not in settings.guards_env_text(cfg) and "nan" not in settings.guards_env_text(cfg)


def test_bool_never_counts_as_a_number(write_config):
    write_config("[limiter]\nmax_runs = true\n")
    assert config.load().limiter.max_runs == 8


@pytest.mark.parametrize("raw", ["inf", "nan", "-inf"])
def test_set_refuses_non_finite_numbers(raw):
    with pytest.raises(settings.SettingsError, match="expected a number"):
        settings.set_value("guards.memcap_cap_gb", raw)


def test_set_keeps_crlf_line_endings(write_config):
    p = write_config("")
    p.write_bytes(b"[disk]\r\nwarn_gb = 100.0  # warn\r\nclean_gb = 50.0\r\n")
    settings.set_value("disk.warn_gb", "90")
    settings.set_value("disk.urgent_gb", "10")
    raw = p.read_bytes()
    assert b"warn_gb = 90.0" in raw and b"urgent_gb = 10.0" in raw
    assert raw.count(b"\n") == raw.count(b"\r\n")
    assert config.load().disk.warn_gb == 90.0


def test_set_refuses_to_edit_inside_a_multi_line_value(write_config):
    p = write_config('[disk]\nworktree_roots = [\n  "~/a",\n]\n')
    before = p.read_text()
    with pytest.raises(settings.SettingsError, match=r"edit .* by hand"):
        settings.set_value("disk.worktree_roots", '["~/b"]')
    assert p.read_text() == before


def test_set_leaves_no_temporary_files(write_config):
    p = write_config("[disk]\nwarn_gb = 100.0\n")
    settings.set_value("disk.warn_gb", "90")
    assert not [f.name for f in p.parent.iterdir() if f.name.endswith(".tmp")]


def test_set_turns_an_unexpected_error_into_a_message(write_config, monkeypatch):
    write_config("[disk]\nwarn_gb = 100.0\n")
    monkeypatch.setattr(settings, "_edit", lambda *a: 1 / 0)
    with pytest.raises(settings.SettingsError, match=r"could not change disk\.warn_gb"):
        settings.set_value("disk.warn_gb", "90")


def test_interval_environment_overrides_are_not_reported_as_invalid(write_config, monkeypatch):
    write_config("[collect]\nhost_interval_s = 5.0\n")
    monkeypatch.setenv("AGENTPROF_INTERVAL_HOST", "0.5")
    assert settings.check() == []
    settings.set_value("collect.host_interval_s", "10")  # not refused as "would fall back"
    assert config.load(apply_env=False).collect.host_interval_s == 10.0


def test_reload_tracks_outcome_rules_for_restart(write_config):
    p = write_config(BASE)
    c, _ = _collector()
    try:
        _touch(p, BASE + "[outcome]\ninfra_exit_codes = [126, 127, 99]\n")
        c.cycle()
        assert c.settings_status["after_restart"] == ["outcome"]
    finally:
        c.close()


def test_deleting_the_file_means_defaults_and_is_logged(write_config):
    p = write_config(BASE + "[guards]\nbuild_max_dotnet = 2\n")
    c, _ = _collector()
    try:
        p.unlink()
        c.cycle()
        assert c.cfg.guards.build_max_dotnet == 3
        assert _settings_log(c)[-1][1] == "settings file removed; defaults in force"
        assert "BUILD_MAX_DOTNET=3" in settings.guards_env_path().read_text()
    finally:
        c.close()


def test_collector_starts_on_defaults_when_the_file_is_broken(write_config):
    write_config("[guards\nbuild_max_dotnet = 1\n")
    cfg, error = config.load_safe()
    assert error and cfg.guards.build_max_dotnet == 3
    cfg.collect.docker_enabled = False
    c = Collector(cfg)
    sent: list = []
    c.settings_notify_fn = lambda t, m: sent.append((t, m))
    c.open()
    try:
        assert c.settings_status["error"] and len(sent) == 1
        assert _settings_log(c)[0][0] == "error"
        c.cycle()  # unchanged broken file: no second banner
        assert len(sent) == 1
    finally:
        c.close()


def test_startup_reports_problems_in_the_file(write_config):
    write_config(BASE + "[guards]\nbuild_max_node = 0\n")
    c, _ = _collector()
    try:
        assert c.settings_status["problems"] == [
            "guards.build_max_node: 0 is not valid here; using 4 instead"
        ]
        c.cycle()  # the status file is written at the end of a cycle
        assert "guards.build_max_node: 0 is not valid here" in ap("status").stdout
    finally:
        c.close()


def test_cli_explains_a_broken_file_instead_of_a_traceback(write_config):
    write_config("[disk\n")
    r = ap("incidents")
    assert r.returncode == 1 and "not valid TOML" in r.stderr and "Traceback" not in r.stderr
    assert "showing the defaults" in ap("settings").stdout


def test_every_guard_setting_has_help_text():
    reg = settings.registry()
    for section, key in config.GUARD_ENV.values():
        assert reg[f"{section}.{key}"].help, f"{section}.{key}"
