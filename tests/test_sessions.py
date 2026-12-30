from __future__ import annotations

import json
import os
import time
from pathlib import Path

from agentprof import sessions
from agentprof.redact import hash_value

SID_A = "0265dd35-71cc-4675-aa2c-1489904a2d1f"
SID_B = "422f4cf9-ef0c-4503-a474-f541f29ecd4c"


def _transcript(root: Path, project: str, sid: str, lines: list[dict], age_s: float = 0) -> Path:
    d = root / project
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    if age_s:
        t = time.time() - age_s
        os.utime(f, (t, t))
    return f


def _root() -> Path:
    return Path(os.environ["AGENTPROF_CLAUDE_PROJECTS"])


def test_describe_finds_title_and_folder_of_the_latest_lines():
    _transcript(_root(), "-Users-x-dash-agents", SID_A, [
        {"type": "user", "cwd": "/Users/x/_code/duxre/old-folder"},
        {"type": "ai-title", "aiTitle": "First title"},
        {"type": "user", "cwd": "/Users/x/_code/duxre/dash-agents-dm-3a-8821"},
        {"type": "ai-title", "aiTitle": "DASH-8494 DM-3a runtime subtasks"},
    ])  # fmt: skip
    h = hash_value(SID_A)
    assert sessions.describe({h}) == {
        h: {"title": "DASH-8494 DM-3a runtime subtasks", "folder": "dash-agents-dm-3a-8821"}
    }


def test_describe_matches_an_8_character_prefix_and_skips_unknown_and_short():
    _transcript(_root(), "p", SID_B, [{"cwd": "/w/dr-busy-prospects-a"}])
    prefix = hash_value(SID_B)[:8]
    assert sessions.describe({prefix, "deadbeefdead", "abc"}) == {
        prefix: {"folder": "dr-busy-prospects-a"}
    }


def test_describe_ignores_old_transcripts():
    _transcript(_root(), "p", SID_A, [{"aiTitle": "t"}], age_s=sessions.MAX_AGE_S + 60)
    assert sessions.describe({hash_value(SID_A)}) == {}


def test_describe_survives_cut_and_bad_lines():
    d = _root() / "p"
    d.mkdir()
    (d / f"{SID_A}.jsonl").write_text('{"cwd": "/half\n[1, 2]\nnot json\n{"aiTitle": "ok"}\n')
    assert sessions.describe({hash_value(SID_A)}) == {hash_value(SID_A): {"title": "ok"}}


def test_describe_caches_answers(monkeypatch):
    _transcript(_root(), "p", SID_A, [{"aiTitle": "t1"}])
    h = hash_value(SID_A)
    assert sessions.describe({h}, now=100.0) == {h: {"title": "t1"}}
    calls = []
    monkeypatch.setattr(sessions, "_scan", lambda w, now: calls.append(w) or {})
    assert sessions.describe({h}, now=200.0) == {h: {"title": "t1"}}  # cached
    assert calls == []
    sessions.describe({h}, now=100.0 + sessions.CACHE_S + 1)  # expired: scanned again
    assert calls == [{h}]


def test_describe_without_projects_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTPROF_CLAUDE_PROJECTS", str(tmp_path / "missing"))
    assert sessions.describe({"abcdef123456"}) == {}


def test_label():
    assert sessions.label("abcdef123456", None) == "abcdef12"
    assert sessions.label("abcdef123456", {"folder": "f"}) == "f"
    assert sessions.label("abcdef123456", {"title": "T"}) == "T"
    assert sessions.label("abcdef123456", {"title": "T", "folder": "f"}) == "T (f)"
