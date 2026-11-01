"""Spool encode/decode, partial lines, bounds (spec §D.3, §F.3.8)."""

import json

from agentprof.jobs import events as ev


def test_job_id_shape():
    jid = ev.new_job_id()
    assert ev.is_valid_job_id(jid)
    assert jid[14] == "4" and jid[19] in "89ab"
    assert not ev.is_valid_job_id("not-a-uuid")
    assert not ev.is_valid_job_id("zzzzzzzz-zzzz-4zzz-8zzz-zzzzzzzzzzzz")


def test_encode_roundtrip():
    line = ev.encode("j", "requested", "2026-01-01T00:00:00.000000Z", 5, {"category": "pytest"})
    assert line.endswith(b"\n") and len(line) < ev.MAX_LINE_BYTES
    res = ev.decode(line)
    assert res.events[0]["detail"] == {"category": "pytest"} and res.consumed == len(line)


def test_oversized_detail_dropped_not_truncated():
    line = ev.encode("j", "note", "t", 1, {"x": "y" * 5000})
    obj = json.loads(line)
    assert obj["detail"] == {"reason": "detail_too_large"}


def test_partial_trailing_line_left_unconsumed():
    a = ev.encode("j", "requested", "t", 1)
    b = ev.encode("j", "started", "t", 2)
    data = a + b[: len(b) // 2]
    res = ev.decode(data)
    assert len(res.events) == 1 and res.consumed == len(a) and res.trailing_partial


def test_bad_lines_counted():
    data = b'{"not": "an event"}\nnot json\n' + ev.encode("j", "started", "t", 2)
    res = ev.decode(data)
    assert res.bad_lines == 2 and len(res.events) == 1


def test_writer_caps_events_and_keeps_terminal(tmp_path):
    w = ev.SpoolWriter(str(tmp_path), ev.new_job_id())
    for i in range(50):
        w.emit("note", "t", i)
    assert w.emit("finished", "t", 99, {"exit_code": 0})
    w.close()
    with open(w.path) as fh:
        lines = fh.read().splitlines()
    assert len(lines) == ev.MAX_EVENTS_PER_JOB
    last = json.loads(lines[-1])
    assert last["event"] == "finished" and last["detail"]["events_dropped"] > 0


def test_writer_never_raises(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        w = ev.SpoolWriter(str(ro / "spool"), ev.new_job_id())
        assert w.emit("requested", "t", 1) is False
        assert w.ok is False
    finally:
        ro.chmod(0o700)


def test_side_file_names():
    jid = ev.new_job_id()
    name = ev.spool_filename(jid, "note-1")
    assert ev.is_side_file(name) and ev.job_id_from_filename(name) == jid
    assert ev.job_id_from_filename("garbage.jsonl") is None
