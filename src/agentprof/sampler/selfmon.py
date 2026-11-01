"""Collector self-measurement (spec §I.12, §J.0)."""

from __future__ import annotations

import os

import psutil

from agentprof import clock


class SelfMonitor:
    def __init__(self, psutil_mod=psutil) -> None:
        self.proc = psutil_mod.Process(os.getpid())
        self.start_mono = clock.mono_now()
        try:
            t = self.proc.cpu_times()
            self.start_cpu = t.user + t.system
        except Exception:
            self.start_cpu = 0.0
        self.failures: dict[str, int] = {}

    def fail(self, component: str) -> None:
        self.failures[component] = self.failures.get(component, 0) + 1

    def measure(self) -> tuple[float | None, int | None]:
        """(CPU % of one core averaged since start, current RSS bytes)."""
        try:
            t = self.proc.cpu_times()
            elapsed = (clock.mono_now() - self.start_mono) / 1e9
            cpu = 100.0 * ((t.user + t.system) - self.start_cpu) / elapsed if elapsed > 0 else None
        except Exception:
            cpu = None
        try:
            rss = self.proc.memory_info().rss
        except Exception:
            rss = None
        return (round(cpu, 3) if cpu is not None else None), rss
