"""Ranked offload candidates (spec §G.3). Transparent, configurable weights.

score = w1*frequency + w2*queue_delay_share + w3*resource_share + w4*(1 - setup_overhead)
      + w5*(1 - dependency_complexity) + w6*os_arch_compatibility + w7*(1 - local_coupling)

Every factor is in [0, 1]. Factors that cannot be measured locally (dependency complexity,
OS/arch compatibility, local coupling) come from ``[offload.category_hints]`` in the config
or built-in priors; anything unknown is 0.5 and flagged "unresolved".

Each row is a *candidate for an experiment*: local telemetry cannot predict remote
performance, it can only rank what is worth testing remotely.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from agentprof.analysis.correlate import median
from agentprof.config import OffloadConfig

LABEL = "candidate for an experiment"

# Built-in priors (still labeled as priors in the report). None = unknown.
_PRIORS: dict[str, dict[str, float | None]] = {
    "pytest": {"dependency_complexity": None, "os_arch_compatibility": None, "local_coupling": 0.6},
    "dotnet-build": {
        "dependency_complexity": 0.4,
        "os_arch_compatibility": None,
        "local_coupling": 0.7,
    },
    "dotnet-test": {
        "dependency_complexity": None,
        "os_arch_compatibility": None,
        "local_coupling": 0.6,
    },
    "docker-compose": {
        "dependency_complexity": 0.8,
        "os_arch_compatibility": None,
        "local_coupling": 0.8,
    },
    "npm": {"dependency_complexity": 0.3, "os_arch_compatibility": 0.8, "local_coupling": 0.8},
    "make": {"dependency_complexity": None, "os_arch_compatibility": None, "local_coupling": None},
}
UNKNOWN = 0.5


@dataclass
class Candidate:
    category: str
    score: float
    factors: dict[str, float]
    unresolved: list[str] = field(default_factory=list)
    jobs: int = 0
    median_wall_s: float | None = None


def setup_overhead_penalty(median_wall_s: float | None) -> float:
    """1.0 for sub-30 s jobs (offloading rarely wins), falling linearly to 0 at 120 s."""
    if median_wall_s is None:
        return 1.0
    if median_wall_s < 30:
        return 1.0
    if median_wall_s >= 120:
        return 0.0
    return 1.0 - (median_wall_s - 30) / 90.0


def rank(jobs: list[dict], days: float, cfg: OffloadConfig) -> list[Candidate]:
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        by_cat[j["category"]].append(j)
    if not by_cat:
        return []
    days = max(days, 1e-9)

    freq = {c: len(js) / days for c, js in by_cat.items()}
    max_freq = max(freq.values()) or 1.0
    # Per-job queue delay averaged per category (never summed across overlapping jobs).
    mean_q = {
        c: (sum(q) / len(q))
        if (q := [j["queue_s"] for j in js if j.get("queue_s") is not None])
        else 0.0
        for c, js in by_cat.items()
    }
    total_q = sum(mean_q.values())
    cpu = {
        c: sum(j.get("attributed_cpu_s") or j.get("rusage_cpu_s") or 0.0 for j in js)
        for c, js in by_cat.items()
    }
    rss = {c: sum(j.get("peak_rss_sum") or 0 for j in js) for c, js in by_cat.items()}
    tot_cpu, tot_rss = sum(cpu.values()), sum(rss.values())

    weights = (
        cfg.w_frequency,
        cfg.w_queue_delay,
        cfg.w_resource,
        cfg.w_setup_overhead,
        cfg.w_dependency,
        cfg.w_os_arch,
        cfg.w_local_coupling,
    )
    out = []
    for c, js in by_cat.items():
        hints = {**_PRIORS.get(c, {}), **(cfg.category_hints.get(c) or {})}
        unresolved = []

        def hint(name: str, _hints=hints, _unresolved=unresolved) -> float:
            v = _hints.get(name)
            if v is None:
                _unresolved.append(name)
                return UNKNOWN
            return float(v)

        walls = [j["turnaround_s"] for j in js if j.get("turnaround_s") is not None]
        med_wall = median(walls)
        f = {
            "frequency": freq[c] / max_freq,
            "queue_delay_share": (mean_q[c] / total_q) if total_q > 0 else 0.0,
            "resource_share": 0.5 * (cpu[c] / tot_cpu if tot_cpu else 0.0)
            + 0.5 * (rss[c] / tot_rss if tot_rss else 0.0),
            "setup_overhead": setup_overhead_penalty(med_wall),
            "dependency_complexity": hint("dependency_complexity"),
            "os_arch_compatibility": hint("os_arch_compatibility"),
            "local_coupling": hint("local_coupling"),
        }
        terms = (
            f["frequency"],
            f["queue_delay_share"],
            f["resource_share"],
            1 - f["setup_overhead"],
            1 - f["dependency_complexity"],
            f["os_arch_compatibility"],
            1 - f["local_coupling"],
        )
        score = sum(w * t for w, t in zip(weights, terms, strict=True))
        out.append(
            Candidate(
                category=c,
                score=round(score, 4),
                factors={k: round(v, 3) for k, v in f.items()},
                unresolved=unresolved,
                jobs=len(js),
                median_wall_s=med_wall,
            )
        )
    out.sort(key=lambda x: -x.score)
    return out
