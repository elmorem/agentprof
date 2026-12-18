"""The docker CLI's current context, read from its config file (no docker command needed)."""

from __future__ import annotations

import json
import os
from pathlib import Path


def config_file() -> Path:
    base = os.environ.get("DOCKER_CONFIG")
    return (
        Path(base).expanduser() / "config.json" if base else Path.home() / ".docker" / "config.json"
    )


def current_context(path: Path | None = None) -> str:
    """The context `docker context show` reports, ignoring DOCKER_CONTEXT / DOCKER_HOST."""
    try:
        data = json.loads((path or config_file()).read_text())
    except (OSError, ValueError):
        return "default"
    ctx = data.get("currentContext") if isinstance(data, dict) else None
    return ctx if isinstance(ctx, str) and ctx else "default"
