"""Outcome classification (spec §D.3 ``finished``). The rule table is configurable.

Config (``[outcome]`` in config.toml)::

    infra_exit_codes = [126, 127]          # launcher-level failures (not executable / not found)
    cancel_signals = ["SIGINT", "SIGTERM", "SIGHUP", "SIGKILL", "SIGQUIT"]

    [outcome.category_exit_codes.pytest]   # per-category overrides, exit code -> outcome
    "2" = "cancelled"                      # pytest: interrupted (it catches SIGINT itself)
    "3" = "infra_failure"                  # pytest: internal error
    "4" = "infra_failure"                  # pytest: usage error

Outcomes stored on the job row: success | failure | cancelled | infra_failure | unknown.
``classification`` adds the finer label (e.g. ``test_or_build_failure``).
"""

from __future__ import annotations

import signal

OUTCOMES = ("success", "failure", "cancelled", "infra_failure", "unknown")

DEFAULT_RULES: dict = {
    "infra_exit_codes": [126, 127],
    "cancel_signals": ["SIGINT", "SIGTERM", "SIGHUP", "SIGKILL", "SIGQUIT"],
    "category_exit_codes": {
        "pytest": {"2": "cancelled", "3": "infra_failure", "4": "infra_failure"},
    },
}


def _sig_number(name_or_num) -> int | None:
    if isinstance(name_or_num, int):
        return name_or_num
    try:
        return int(getattr(signal, str(name_or_num)))
    except (AttributeError, TypeError, ValueError):
        return None


def merged_rules(user: dict | None) -> dict:
    rules = {
        "infra_exit_codes": list(DEFAULT_RULES["infra_exit_codes"]),
        "cancel_signals": list(DEFAULT_RULES["cancel_signals"]),
        "category_exit_codes": {
            k: dict(v) for k, v in DEFAULT_RULES["category_exit_codes"].items()
        },
    }
    if not user:
        return rules
    if "infra_exit_codes" in user:
        rules["infra_exit_codes"] = [int(x) for x in user["infra_exit_codes"]]
    if "cancel_signals" in user:
        rules["cancel_signals"] = list(user["cancel_signals"])
    for cat, table in (user.get("category_exit_codes") or {}).items():
        rules["category_exit_codes"].setdefault(cat, {}).update(
            {str(k): str(v) for k, v in table.items()}
        )
    return rules


def classify(
    *,
    category: str,
    exit_code: int | None,
    signal_number: int | None,
    exec_failed: bool = False,
    signals_received: list[int] | None = None,
    rules: dict | None = None,
) -> tuple[str, str]:
    """Return ``(outcome, classification)``."""
    rules = rules or merged_rules(None)
    cancel = {n for n in (_sig_number(s) for s in rules["cancel_signals"]) if n is not None}
    if exec_failed:
        return "infra_failure", "exec_failed"
    if signal_number is not None:
        if signal_number in cancel:
            return "cancelled", "signal"
        return "failure", "crashed_by_signal"
    if exit_code is None:
        return "unknown", "no_exit_status"
    if exit_code == 0:
        return "success", "success"
    override = rules["category_exit_codes"].get(category, {}).get(str(exit_code))
    if override in OUTCOMES:
        return override, f"{category}_exit_{exit_code}"
    if exit_code in rules["infra_exit_codes"]:
        return "infra_failure", "launcher_error"
    if signals_received and any(s in cancel for s in signals_received):
        # The child handled the forwarded signal itself and exited non-zero.
        return "cancelled", "signal_handled_by_child"
    return "failure", "test_or_build_failure"
