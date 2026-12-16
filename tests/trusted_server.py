"""Tests that open a project of their own say here that they trust it."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from project_service import ProjectService  # noqa: E402


def trust_own_project(server: Any) -> Any:
    """For a server.py that was loaded into the test's own process."""
    server.PROJECTS.answered = True
    server.JOBS.restore()
    return server


def trust_beforehand(projects_file: Path, *projects: Path) -> str:
    """For a Studio that is about to start with this private settings file."""
    for project in projects:
        service = ProjectService(project, busy=list, config_path=projects_file)
        service.answer_trust(str(service.current), True)
    return str(projects_file)
