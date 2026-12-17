"""Shared readiness check for the live scripts that need a configured AI provider."""

from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_runtime  # noqa: E402

NO_PROVIDER = "Studio has no AI provider configured. Configure one in Studio, then run this script again."


def require_saved_provider() -> None:
    """Fail before a script changes anything when Studio has no AI provider."""
    settings, _error = agent_runtime.load_saved_config(agent_runtime.default_config_path())
    assert settings.get("provider"), NO_PROVIDER


def agent_ready(status: dict) -> bool:
    """True once the owned agent is ready.

    Waiting cannot help when Studio has no AI provider, so that fails at once.
    """
    if status.get("state") == "not_configured":
        raise AssertionError(NO_PROVIDER)
    return status.get("ready") is True
