"""§I.12 overhead measurement plumbing (the full 60 s run is `agentprof doctor --overhead`)."""

import pytest

from agentprof import overhead


def test_verdict_logic():
    r = {
        "observer_cpu_percent_avg": 0.8,
        "observer_rss_mb_max": 250.0,
        "proc_walk_ms_p99": None,
        "db_growth_mb_per_day": 50.0,
        "wrapper": {"added_median_ms": 22.0},
    }
    v = overhead.verdict(r)
    assert v == {
        "collector_cpu": "PASS",
        "collector_rss": "OVER BUDGET",
        "cycle_p99": "not measured",
        "wrapper_latency": "OVER BUDGET",
        "db_growth": "PASS",
    }


def test_measure_wrapper_small():
    res = overhead.measure_wrapper(runs=3)
    assert res["runs"] == 3 and res["wrapped_median_ms"] > res["control_median_ms"]


@pytest.mark.slow
def test_short_overhead_run_end_to_end():
    res = overhead.run(seconds=4, wrapper_runs=5, progress=lambda _m: None)
    assert res["cycles"] >= 1
    assert res["cycle_ms_p50"] is not None
    assert set(res["verdict"]) == {
        "collector_cpu",
        "collector_rss",
        "cycle_p99",
        "wrapper_latency",
        "db_growth",
    }
    assert "OVER BUDGET" in overhead.render(res) or "PASS" in overhead.render(res)
