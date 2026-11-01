"""doctor: read-only, names-only discovery (§F.1)."""

from __future__ import annotations

import json
import os

from agentprof import config, discovery


def test_rc_scan_reports_names_and_lines_only(tmp_path):
    rc = tmp_path / ".zshrc"
    rc.write_text(
        "export GH_TOKEN=supersecret\n"
        "ptest() {\n"
        '  LIMIT=6 pytest -n 4 "$@"  # secret comment\n'
        "}\n"
        "alias pt='pytest -x'\n"
    )
    hits = discovery._scan_rc(rc)
    assert [h["line"] for h in hits] == [3, 5]
    assert hits[0]["defines"] == "function ptest" and hits[1]["defines"] == "alias pt"
    assert "supersecret" not in json.dumps(hits) and "secret comment" not in json.dumps(hits)


def test_hook_discovery_finds_limiter_script(tmp_path):
    proj = tmp_path / "proj"
    (proj / ".claude" / "hooks").mkdir(parents=True)
    script = proj / ".claude" / "hooks" / "pytest_guard.sh"
    script.write_text("#!/bin/sh\nMAX_PYTEST=6\nflock /tmp/x pytest -n auto\n")
    settings = proj / ".claude" / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "$CLAUDE_PROJECT_DIR/.claude/hooks/pytest_guard.sh --api-key=abcdef123456",
                                }
                            ],
                        }
                    ]
                },
                "env": {"SECRET": "do-not-read"},
            }
        )
    )
    entries = discovery._hook_entries(settings)
    assert len(entries) == 1
    e = entries[0]
    assert e["event"] == "PreToolUse" and e["matcher"] == "Bash"
    assert "abcdef123456" not in e["command"]
    assert e["script_flags"]["flock"] and e["script_flags"]["pytest"]
    assert e["script_flags"]["limit_assignments"] == ["MAX_PYTEST=6"]
    assert e["script_flags"]["xdist_n_values"] == ["auto"]
    assert "do-not-read" not in json.dumps(entries)


def test_env_names_only(monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "--secret-value-xyz")
    env = discovery.environment()
    assert "PYTEST_ADDOPTS" in env["relevant_env_var_names"]
    assert "secret-value-xyz" not in json.dumps(env)


def test_compose_services(tmp_path):
    f = tmp_path / "docker-compose.yml"
    f.write_text(
        "version: '3'\nservices:\n  db:\n    image: postgis\n    environment:\n      PASSWORD: x\n  cache:\n    image: redis\nvolumes:\n  data:\n"
    )
    assert discovery._compose_services(f) == ["db", "cache"]


def test_pytest_config_xdist(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "-n 4 --maxprocesses=6"\n'
    )
    cfg = discovery._pytest_config(tmp_path)
    assert cfg["pyproject.toml"]["xdist_n"] == ["4"] and cfg["pyproject.toml"]["maxprocesses"] == [
        "6"
    ]


def test_inventory_smoke_with_stubbed_commands(tmp_path, monkeypatch):
    repo = tmp_path / "dev" / "myrepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "uv.lock").write_text("")
    monkeypatch.setattr(discovery, "sh", lambda cmd, timeout=8.0: (None, ""))
    cfg = config.load()
    cfg.discovery.dev_roots = [str(tmp_path / "dev")]
    rep = discovery.inventory(cfg)
    assert rep["projects"]["repo_count"] == 1
    assert rep["projects"]["repos"][0]["python_env"] == ["uv"]
    assert rep["open_questions"] and any(
        "invocations, xdist workers, or both" in q for q in rep["open_questions"]
    )
    text = discovery.render_text(rep)
    assert "Open questions for Mark" in text
    assert os.path.expanduser("~") not in json.dumps(rep["projects"]), "home paths shown as ~"


def test_memory_events_summarises_jetsam_only(tmp_path):
    body = {
        "largestProcess": "com.apple.Virtualization.Virtual",
        "memoryStatus": {"pageSize": 16384, "memoryPages": {"free": 18158}},
        "processes": [
            {"name": "a", "reason": "vm-pageshortage", "secret": "do-not-print"},
            {"name": "b", "reason": "vm-pageshortage"},
            {"name": "c"},
        ],
    }
    (tmp_path / "JetsamEvent-2026-10-31-151738.ips").write_text(
        '{"timestamp":"x"}\n' + json.dumps(body)
    )
    (tmp_path / "WindowServer-2026-10-30.hang").write_text("binary-ish")
    (tmp_path / "Safari-2026.ips").write_text("unrelated")
    ev = discovery.memory_events(dirs=[tmp_path])
    assert {e["file"] for e in ev} == {
        "JetsamEvent-2026-10-31-151738.ips",
        "WindowServer-2026-10-30.hang",
    }
    j = next(e for e in ev if e["file"].startswith("Jetsam"))
    assert j["kill_reasons"] == {"vm-pageshortage": 2} and j["free_mb"] == 284
    assert "do-not-print" not in json.dumps(ev)
