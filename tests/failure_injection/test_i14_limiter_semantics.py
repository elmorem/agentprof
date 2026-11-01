"""§I.14 Limiter semantics preserved: same queuing, same slots used, same exit codes."""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from helpers import AP, env_with, make_fake_limiter, py_script


def _max_overlap(intervals):
    ev = sorted(
        [(s, 1) for s, _ in intervals] + [(e, -1) for _, e in intervals], key=lambda x: (x[0], x[1])
    )
    cur = best = 0
    for _, d in ev:
        cur += d
        best = max(best, cur)
    return best


def _run_batch(tmp_path, tag, wrap):
    limiter = make_fake_limiter(tmp_path)
    log = tmp_path / f"{tag}.log"
    work = py_script(
        tmp_path,
        "work.py",
        f"""
        import json, sys, time
        s = time.time(); time.sleep(0.4); e = time.time()
        with open({str(log)!r}, "a") as fh:
            fh.write(json.dumps([s, e]) + "\\n")
        sys.exit(7)
        """,
    )
    env = env_with(FAKE_LIMIT=2, FAKE_LIMIT_DIR=tmp_path / f"slots-{tag}")
    import sys

    cmd = [str(limiter), sys.executable, str(work)]
    if wrap:
        cmd = [*AP, "run", "--", *cmd]
    procs = []
    for _ in range(5):
        procs.append(subprocess.Popen(cmd, env=env))
        time.sleep(0.05)
    codes = [p.wait(timeout=30) for p in procs]
    intervals = [tuple(json.loads(line)) for line in log.read_text().splitlines()]
    return codes, intervals


@pytest.mark.slow
def test_limiter_with_and_without_wrapper(tmp_path):
    codes_direct, iv_direct = _run_batch(tmp_path, "direct", wrap=False)
    codes_wrapped, iv_wrapped = _run_batch(tmp_path, "wrapped", wrap=True)
    assert codes_direct == codes_wrapped == [7] * 5
    assert len(iv_direct) == len(iv_wrapped) == 5
    assert _max_overlap(iv_direct) == _max_overlap(iv_wrapped) == 2, (
        "same number of concurrent slots"
    )
