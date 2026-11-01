from agentprof import clock
from agentprof.clock import ClockPair, DriftDetector

S = 1_000_000_000


def pair(wall_s, mono_s, awake_s):
    return ClockPair(
        clock.format_utc(int(wall_s * S)), int(mono_s * S), int(wall_s * S), int(awake_s * S)
    )


def test_format_is_fixed_width_and_sortable():
    a, b = clock.format_utc(1 * S), clock.format_utc(10_000 * S + 5)
    assert len(a) == len(b) == 27 and a < b
    assert abs(clock.parse_utc(b) - 10_000) < 1e-5


def test_normal_cycle_no_events():
    d = DriftDetector(interval_s=5)
    assert d.check(pair(1000, 100, 100)) == []
    assert d.check(pair(1005, 105, 105)) == []


def test_mono_clocks_are_monotonic():
    a, b = clock.mono_now(), clock.mono_now()
    assert b >= a
