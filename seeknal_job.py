#!/usr/bin/env python3
"""Start Seeknal so that a project's .env cannot redirect the user's Atlas login.

usage: seeknal_job.py [--atlas-rules] <seeknal> [argument ...]

Runs in the managed runtime and in the project folder. With --atlas-rules the
command is one in which Seeknal asks Atlas for permission: it does not start
when the only Atlas address is in the project's .env.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

from environment_service import project_dotenv_guard


def main() -> None:
    command = sys.argv[1:]
    atlas_rules = command[:1] == ["--atlas-rules"]
    if atlas_rules:
        command = command[1:]
    if not command:
        raise SystemExit("usage: seeknal_job.py [--atlas-rules] <seeknal> [argument ...]")
    try:
        guard = project_dotenv_guard(Path.cwd(), os.environ)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Not started: the project's .env could not be read ({type(error).__name__}).")
    if atlas_rules and guard.only_addresses:
        raise SystemExit(
            f"Not started: {' and '.join(guard.only_addresses)} is set only in this project's .env. Your Atlas "
            "login would go to that address, so Studio does not use it, and without an address Atlas rules "
            "would not apply.\n"
            "If you trust the address, export ATLAS_API_URL in the shell before you start Studio, or save it "
            "for all your projects:\n"
            "  seeknal auth config set --api-url <address>"
        )
    if atlas_rules and guard.ignored:
        print(
            f"[INFO] Ignored from the project's .env: {', '.join(guard.ignored)}. "
            "Studio takes Atlas and proxy settings only from your own environment or Seeknal's saved config.",
            flush=True,
        )
    try:
        os.environ.update(guard.values)
        # Replace this process: the job keeps its process group and project lock.
        os.execv(command[0], command)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Not started: Seeknal could not be started ({error}).")


if __name__ == "__main__":
    main()
