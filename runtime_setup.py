#!/usr/bin/env python3
"""Create and verify Studio's isolated, reproducible Seeknal SDK runtime."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from runtime_resolver import (
    DEFAULT_CONFIG,
    ROOT,
    RUNTIME_DIR,
    SUPPORTED_SEEKNAL_VERSION,
    resolve_runtime,
)


VENV = RUNTIME_DIR / "venv"
LOCK = ROOT / "requirements-runtime.lock.txt"
# requirements-runtime.lock.txt is compiled for Python 3.11.5 and newer.
MIN_PYTHON = (3, 11, 5)
PYTHON_REQUEST = ">=3.11.5,<3.12"
# Studio's children run with PYTHONDONTWRITEBYTECODE=1, so bytecode must be
# written at install time; otherwise every graph request cold-compiles Seeknal.
# A few vendored files never compile (templates, other Python versions).
MAX_UNCOMPILED_FRACTION = 0.02
_BYTECODE_SCRIPT = r"""
import importlib.util, json, sys
from pathlib import Path
total = missing = 0
for source in Path(sys.argv[1]).rglob("*.py"):
    total += 1
    if not Path(importlib.util.cache_from_source(str(source))).is_file():
        missing += 1
print(json.dumps({"modules": total, "missing": missing}))
"""


def _uv() -> Path:
    configured = os.environ.get("UV")
    candidates = []
    if configured:
        candidates.append(Path(configured).expanduser())
    candidates.append(Path.home() / ".local" / "bin" / "uv")
    discovered = shutil.which("uv")
    if discovered:
        candidates.append(Path(discovered))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError("uv is required to build the managed Seeknal runtime")


def _python_version(python: Path) -> tuple[int, int, int]:
    try:
        completed = subprocess.run(
            [str(python), "-I", "-c", "import sys; print(*sys.version_info[:3])"],
            capture_output=True, text=True, timeout=30, check=True,
        )
        major, minor, micro = (int(part) for part in completed.stdout.split())
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise RuntimeError(f"cannot read the Python version of {python}: {error}") from error
    return major, minor, micro


def _supported(version: tuple[int, int, int]) -> bool:
    return MIN_PYTHON <= version < (3, 12)


def _run(command: list[str], *, env: dict[str, str]) -> None:
    subprocess.run(command, check=True, cwd=ROOT, env=env)


def bytecode_status(python: Path, site_packages: Path) -> dict[str, object]:
    """Report whether the runtime's installed modules have bytecode for *python*."""
    completed = subprocess.run(
        [str(python), "-I", "-B", "-c", _BYTECODE_SCRIPT, str(site_packages)],
        check=True, capture_output=True, text=True, timeout=120,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    counts = json.loads(completed.stdout)
    compiled = counts["modules"] > 0 and counts["missing"] <= counts["modules"] * MAX_UNCOMPILED_FRACTION
    return {
        "bytecode_compiled": compiled,
        "modules_without_bytecode": counts["missing"],
        "modules": counts["modules"],
    }


def _report(runtime) -> dict[str, object]:
    payload: dict[str, object] = {
        "python": str(runtime.python), "seeknal": str(runtime.seeknal),
        "sdk_root": str(runtime.sdk_root), "module_file": str(runtime.module_file),
        "version": runtime.version, "dist_version": runtime.dist_version,
        "provenance": runtime.provenance,
    }
    payload.update(bytecode_status(runtime.python, runtime.sdk_root.parent))
    if not payload["bytecode_compiled"]:
        payload["warning"] = (
            "installed modules lack bytecode, so the first graph request can time out; "
            f"rerun python3 runtime_setup.py --python \"$(uv python find '{PYTHON_REQUEST}')\""
        )
    return payload


def ensure_runtime(source_python: Path) -> dict[str, object]:
    if not source_python.is_absolute() or not source_python.is_file():
        raise RuntimeError(f"source Python must be an existing absolute path: {source_python}")
    version = _python_version(source_python)
    if not _supported(version):
        raise RuntimeError(
            "the managed runtime needs Python 3.11.5 or newer 3.11, not "
            f"{'.'.join(map(str, version))}: run uv python install '{PYTHON_REQUEST}', then "
            f"python3 runtime_setup.py --python \"$(uv python find '{PYTHON_REQUEST}')\""
        )
    uv = _uv()
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "UV_CACHE_DIR": str(RUNTIME_DIR / "uv-cache"),
    }
    managed_python = VENV / "bin" / "python"
    # A runtime made before the 3.11.5 floor cannot sync the current lock.
    if managed_python.is_file() and not _supported(_python_version(managed_python)):
        shutil.rmtree(VENV)
    if not managed_python.is_file():
        _run(
            [str(uv), "venv", "--python", str(source_python), str(VENV)],
            env=env,
        )
    if not LOCK.is_file():
        raise RuntimeError(f"managed runtime lockfile is missing: {LOCK}")
    _run(
        [
            str(uv), "pip", "sync", "--python", str(managed_python),
            "--require-hashes", "--compile-bytecode", str(LOCK),
        ],
        env=env,
    )
    config = {
        "schema_version": 1,
        "python": str(managed_python.absolute()),
        "runtime_root": str(RUNTIME_DIR.absolute()),
        "expected_seeknal_version": SUPPORTED_SEEKNAL_VERSION,
        "provenance": "managed-pypi",
    }
    DEFAULT_CONFIG.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return _report(resolve_runtime(environ={}))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", type=Path, default=Path(sys.executable).absolute())
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        payload = _report(resolve_runtime(environ={}))
    else:
        payload = ensure_runtime(args.python.absolute())
    print(json.dumps(payload, indent=2))
    return 0 if payload["bytecode_compiled"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
