#!/usr/bin/env python3
"""Build the unsigned, host-bound Seeknal Studio v1 macOS application."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import shlex
import shutil
import struct
import sys
import tempfile
from typing import Mapping, cast

from runtime_resolver import RuntimeInfo, RuntimeResolutionError, resolve_runtime


ROOT = Path(__file__).resolve().parent
DEFAULT_DESTINATION = ROOT / "dist" / "Seeknal Studio.app"
VERSION = "1.0.0"
SOURCE_FILES = (
    "server.py",
    "engine_bridge.py",
    'agent_runtime.py',
    'agent_worker.py',
    "project_service.py",
    "environment_service.py",
    "repl_service.py",
    "repl_worker.py",
    "runtime_resolver.py",
    "launch.py",
    "index.html",
    "styles.css",
    "app.js",
    "remote_workspace.py",
    "remote_host.py",
    "remote_gateway.py",
    "studio_lint.py",
    "local_access.py",
    "project_lock.py",
    "requirements-runtime.txt",
    "requirements-runtime.lock.txt",
)
DEMO_FILES = (
    ".seeknal-studio-demo",
    "data/customers.csv",
    "data/orders.csv",
    "seeknal/sources/customers.yml",
    "seeknal/sources/orders.yml",
    "seeknal/transforms/clean_orders.yml",
    "seeknal/transforms/customer_features.yml",
    "seeknal/transforms/customer_ltv.yml",
    "seeknal/transforms/revenue_daily.yml",
    "seeknal_project.yml",
)


class BuildError(RuntimeError):
    """The release bundle cannot be built without changing its contract."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def output_path(value: str | os.PathLike[str]) -> Path:
    path = Path(value).expanduser()
    return Path(os.path.abspath(path))


def is_arm64_macho(path: Path) -> bool:
    with path.open("rb") as executable:
        header = executable.read(8)
    if len(header) != 8:
        return False
    magic, cpu_type = struct.unpack("<II", header)
    return magic == 0xFEEDFACF and cpu_type == 0x0100000C


def symlink_component(root: Path, relative: str) -> Path | None:
    current = root
    if current.is_symlink():
        return current
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            return current
    return None


def preflight(
    destination: Path,
    environment: Mapping[str, str],
    *,
    system: str | None = None,
    architecture: str | None = None,
) -> dict[str, object]:
    system = sys.platform if system is None else system
    architecture = platform.machine() if architecture is None else architecture
    if system != "darwin":
        raise BuildError("Seeknal Studio v1 packaging supports macOS only")
    if architecture != "arm64":
        raise BuildError("Seeknal Studio v1 packaging supports arm64 only")
    if destination.exists() or destination.is_symlink():
        raise BuildError(f"{destination} already exists; choose another --output path")

    linked = [name for name in SOURCE_FILES if (ROOT / name).is_symlink()]
    if linked:
        raise BuildError(f"required Studio source must not be a symlink: {linked[0]}")
    missing = [name for name in SOURCE_FILES if not (ROOT / name).is_file()]
    if missing:
        raise BuildError(f"required Studio source is missing: {missing[0]}")
    demo = ROOT / "demo"
    if demo.is_symlink():
        raise BuildError(f"bundled demo root must not be a symlink: {demo}")
    if not demo.is_dir():
        raise BuildError(f"bundled demo is missing: {demo}")
    for relative in DEMO_FILES:
        source = demo / relative
        linked_component = symlink_component(demo, relative)
        if linked_component is not None:
            linked_relative = linked_component.relative_to(demo).as_posix()
            raise BuildError(
                f"bundled demo path must not contain a symlink: {linked_relative}"
            )
        if not source.is_file():
            raise BuildError(f"bundled demo source is missing: {relative}")

    runtime_config = ROOT / ".runtime" / "runtime-config.json"
    if not runtime_config.is_file():
        raise BuildError(
            "managed Seeknal runtime config is missing; run "
            "python3 runtime_setup.py --python <Python-3.11-or-newer> first"
        )
    try:
        runtime = resolve_runtime(config_path=runtime_config, environ={})
    except RuntimeResolutionError as error:
        raise BuildError(f"managed Seeknal runtime is invalid: {error}") from error
    if runtime.dist_version != "2.14.0":
        raise BuildError(
            f"Seeknal 2.14.0 is required; selected runtime is {runtime.dist_version}"
        )

    webframe = Path(
        environment.get(
            "SEEKNAL_WEBFRAME",
            str(ROOT.parent / "webframe-evaluation" / "bin" / "webframe"),
        )
    ).expanduser()
    try:
        webframe = webframe.resolve(strict=True)
    except OSError as error:
        raise BuildError(f"Webframe executable is missing: {webframe}") from error
    if not webframe.is_file() or not os.access(webframe, os.X_OK):
        raise BuildError(f"Webframe is not executable: {webframe}")
    if not is_arm64_macho(webframe):
        raise BuildError(f"Webframe is not a thin arm64 Mach-O executable: {webframe}")

    return {
        "runtime": runtime,
        "runtime_config": runtime_config,
        "webframe": webframe,
        "system": system,
        "architecture": architecture,
    }


def build(
    destination: Path = DEFAULT_DESTINATION,
    environment: Mapping[str, str] | None = None,
    *,
    system: str | None = None,
    architecture: str | None = None,
) -> Path:
    destination = output_path(destination)
    environment = os.environ if environment is None else environment
    inputs = preflight(
        destination,
        environment,
        system=system,
        architecture=architecture,
    )
    runtime = cast(RuntimeInfo, inputs["runtime"])
    runtime_config = inputs["runtime_config"]
    webframe = inputs["webframe"]
    assert isinstance(runtime_config, Path)
    assert isinstance(webframe, Path)

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.build-", dir=destination.parent)
    )
    try:
        executable = staging / "Contents" / "MacOS" / "Seeknal Studio"
        resources = staging / "Contents" / "Resources" / "studio"
        resources.mkdir(parents=True)
        executable.parent.mkdir(parents=True)

        source_hashes: dict[str, str] = {}
        for name in SOURCE_FILES:
            source = ROOT / name
            shutil.copy2(source, resources / name)
            source_hashes[name] = sha256(source)

        packaged_runtime = resources / ".runtime" / "runtime-config.json"
        packaged_runtime.parent.mkdir()
        shutil.copy2(runtime_config, packaged_runtime)
        demo_hashes: dict[str, str] = {}
        for relative in DEMO_FILES:
            source = ROOT / "demo" / relative
            target = resources / "demo" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            demo_hashes[relative] = sha256(source)
        packaged_webframe = resources / "bin" / "webframe"
        packaged_webframe.parent.mkdir()
        shutil.copy2(webframe, packaged_webframe)

        executable.write_text(
            "#!/bin/sh\n"
            "APP_RESOURCES=\"$(CDPATH= cd -- \"$(dirname -- \"$0\")/../Resources/studio\" && pwd)\"\n"
            "export PYTHONDONTWRITEBYTECODE=1\n"
            f"exec {shlex.quote(str(runtime.python))} \"$APP_RESOURCES/launch.py\" \"$@\"\n"
        )
        executable.chmod(0o755)
        with (staging / "Contents" / "Info.plist").open("wb") as output:
            plistlib.dump(
                {
                    "CFBundleName": "Seeknal Studio",
                    "CFBundleDisplayName": "Seeknal Studio",
                    "CFBundleIdentifier": "dev.seeknal.studio.local",
                    "CFBundleExecutable": "Seeknal Studio",
                    "CFBundlePackageType": "APPL",
                    "CFBundleShortVersionString": VERSION,
                    "CFBundleVersion": VERSION,
                    "LSMinimumSystemVersion": "26.2",
                    "NSHighResolutionCapable": True,
                },
                output,
            )

        manifest = {
            "schema_version": 1,
            "studio_version": VERSION,
            "distribution": "unsigned-host-bound",
            "platform": "macOS 26.2",
            "architecture": inputs["architecture"],
            "seeknal_version": runtime.dist_version,
            "runtime_provenance": runtime.provenance,
            "sources": source_hashes,
            "demo_sources": demo_hashes,
            "runtime_config_sha256": sha256(runtime_config),
            "webframe_sha256": sha256(webframe),
        }
        (resources / "source-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
        os.replace(staging, destination)
    except BaseException:
        if staging.exists():
            shutil.rmtree(staging)
        raise
    return destination


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        default=str(DEFAULT_DESTINATION),
        help="new .app destination (must not already exist)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        destination = build(output_path(args.output))
    except BuildError as error:
        raise SystemExit(str(error)) from error
    print(
        f"Built {destination}\n"
        "Seeknal Studio v1 is unsigned and host-bound to the verified external "
        "Seeknal 2.14.0 runtime."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
