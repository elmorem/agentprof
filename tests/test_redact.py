"""§I.10 privacy redaction + §H.2 invariants."""

from __future__ import annotations

import os
import zipfile

import pytest

from agentprof import paths, redact
from helpers import ingest_all, wrapped

SECRET_ARGV = [
    "/Users/someone/venv/bin/pytest",
    "--token=abc123SECRETTOKEN",
    "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY",
    "--password",
    "hunter2hunter2",
    "https://user:pa55word@example.com/repo.git",
    "$(cat ~/.secret_file)",
    "ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
]
SECRET_SUBSTRINGS = [
    "abc123SECRETTOKEN",
    "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY",
    "hunter2hunter2",
    "pa55word",
    ".secret_file",
    "ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
]


def test_category_level_stores_nothing():
    assert redact.redact_argv(SECRET_ARGV, "category") is None
    assert redact.redact_argv(SECRET_ARGV, "none") is None


def test_unknown_level_fails_closed():
    assert redact.redact_argv(SECRET_ARGV, "full") is None
    assert redact.redact_argv(SECRET_ARGV, "") is None


def test_normalized_redacts_secrets_and_paths():
    out = redact.redact_argv(
        [*SECRET_ARGV, "/repo/root/tests/test_x.py", "/Users/me/notes.txt"],
        "normalized",
        home="/Users/me",
        repo_root="/repo/root",
    )
    for s in SECRET_SUBSTRINGS:
        assert s not in out
    assert "--token=[REDACTED]" in out
    assert "AWS_SECRET_ACCESS_KEY=[REDACTED]" in out
    assert "--password [REDACTED]" in out
    assert "https://[REDACTED]@example.com" in out
    assert "$REPO/tests/test_x.py" in out
    assert "$HOME/notes.txt" in out
    assert out.startswith("pytest ")  # argv[0] reduced to basename
    assert "/Users/someone" not in out


def test_normalized_keeps_system_paths_and_strips_env_syntax():
    out = redact.normalize_argv(
        ["make", "-C", "/usr/local/share", "X=${HOME}/y", "$FOO"], home="/h"
    )
    assert "/usr/local/share" in out  # system paths are not user data
    assert "${HOME}" not in out and "$FOO" not in out
    assert "$VAR" in out


def test_extra_patterns_and_bad_pattern_fail_closed():
    out = redact.normalize_argv(["tool", "customer-4711"], extra_patterns=[r"customer-\d+"])
    assert "4711" not in out
    out = redact.normalize_argv(["tool", "anything"], extra_patterns=["(unclosed"])
    assert "anything" not in out


def test_redact_text_and_detail():
    t = redact.redact_text("waited for slot; token=supersecretvalue at /Users/x/y", home="/Users/x")
    assert "supersecretvalue" not in t and "$HOME/y" in t
    d = redact.redact_detail({"category": "pytest", "free": "GH_TOKEN=abcdefabcdef", "n": 3})
    assert d["category"] == "pytest" and d["n"] == 3 and "abcdefabcdef" not in d["free"]


def test_hash_is_truncated_sha256():
    h = redact.hash_value("session-123")
    assert len(h) == 12 and h != "session-123"


def test_cmdline_requires_opt_in():
    assert redact.redact_cmdline(SECRET_ARGV, False) is None
    out = redact.redact_cmdline(SECRET_ARGV, True)
    assert all(s not in out for s in SECRET_SUBSTRINGS)


@pytest.mark.parametrize("level", ["category", "normalized"])
def test_no_secret_reaches_db_file(level, write_config, ap_home, tmp_path):
    """Byte-level scan of the SQLite file (and spool) after wrapping a secret-laden argv."""
    write_config(f'[privacy]\nargv_level = "{level}"\n')
    argv = ["sh", "-c", "exit 0", *SECRET_ARGV[1:]]
    r = wrapped(argv)
    assert r.returncode == 0
    s = ingest_all()
    s.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    s.close()
    blobs = [paths.db_path().read_bytes()]
    for root, _dirs, files in os.walk(ap_home / "spool"):
        for f in files:
            with open(os.path.join(root, f), "rb") as fh:
                blobs.append(fh.read())
    for blob in blobs:
        for secret in SECRET_SUBSTRINGS:
            assert secret.encode() not in blob, f"{secret} leaked at level {level}"


def test_export_rereducts_even_when_opt_ins_misconfigured(write_config, ap_home, tmp_path, store):
    """Even if argv_redacted somehow holds raw text, export drops it and re-redacts notes."""
    from agentprof import config, export

    store.conn.execute(
        "INSERT INTO job (job_id, host_id, category, argv_redacted, queue_note) VALUES "
        "('11111111-1111-4111-8111-111111111111', 'h', 'pytest', ?, ?)",
        ("pytest --token=abc123SECRETTOKEN", "note with GH_TOKEN=hunter2hunter2"),
    )
    store.conn.execute(
        "INSERT INTO job_event (job_id, ts_utc, mono_ns, event, detail_json) VALUES "
        "('11111111-1111-4111-8111-111111111111', '2026-01-01T00:00:00.000000Z', 1, 'requested', ?)",
        ('{"argv_redacted": "pytest --token=abc123SECRETTOKEN", "x": "pa55word"}',),
    )
    out = tmp_path / "e.zip"
    write_config('[privacy]\nargv_level = "normalized"\nstore_cmdline = true\n')
    export.export(store.conn, paths.db_path(), config.load(), out)
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert "MANIFEST.json" in names and "agentprof-redacted.db" in names
        for n in names:
            data = z.read(n)
            for secret in ("abc123SECRETTOKEN", "hunter2hunter2"):
                assert secret.encode() not in data, f"{secret} leaked in {n}"
