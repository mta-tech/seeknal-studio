#!/usr/bin/env python3
"""Package a built Seeknal Studio .app into an unsigned, hdiutil-only disk image.

The image is made in three steps: a fixed-size read-write HFS+ image, a ditto
copy of the app plus an /Applications link, and a conversion to a compressed
read-only image. The .dmg, its .sha256 and a manifest JSON land in --output-dir
under names that never overwrite an existing file. The image is named and
labelled from the git state build_app.py recorded in the app's manifest, which
must match this checkout's HEAD and sources.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

import build_app


ROOT = Path(__file__).resolve().parent
DEFAULT_OUTPUT_DIR = ROOT / "dist" / "installers"
# Same rule as the acceptance harnesses: persisted candidates and evidence are never written.
FORBIDDEN_OUTPUTS = (ROOT / "dist" / "candidates", ROOT / "evidence" / "studio-v1")
FORMATS = ("ULFO", "UDZO", "ULMO")
FILESYSTEM = "HFS+"
LAYOUT = "GPTSPUD"
APP_NAME = "Seeknal Studio.app"
# Image size: the app's du with 20% headroom for HFS+ allocation, plus a fixed margin.
SIZE_FACTOR = 1.2
SIZE_MARGIN_MB = 64
COMMAND_TIMEOUT = 1800
# Absolute paths, as in build_app.py: a PATH entry cannot substitute a tool.
HDIUTIL = "/usr/bin/hdiutil"
DITTO = "/usr/bin/ditto"
CODESIGN = "/usr/bin/codesign"
GIT = "/usr/bin/git"
SW_VERS = "/usr/bin/sw_vers"
DU = "/usr/bin/du"
# Volume entries macOS may create on its own while the image is attached.
SYSTEM_VOLUME_ENTRIES = (".fseventsd", ".Trashes")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class DmgError(RuntimeError):
    """The disk image cannot be built without breaking its contract."""


def run_tool(argv: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DmgError(f"{Path(argv[0]).name} failed: {error}") from error
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()[-2000:]
        raise DmgError(f"{' '.join(argv[:2])} failed with exit {completed.returncode}: {detail}")
    return completed


def inside(path: Path, root: Path) -> bool:
    candidate = Path(os.path.realpath(path))
    for base in {root, Path(os.path.realpath(root))}:
        if candidate == base or base in candidate.parents:
            return True
    return False


def artifact_name(version: str, head: str, dirty: bool = False) -> str:
    # Phase 2a images are never signed or notarized, so "-unsigned" is not optional:
    # an app carrying the placeholder bundle id can only ship under such a name.
    # "-dirty" marks an app built from a tree with uncommitted changes.
    return f"Seeknal-Studio-{version}-arm64-unsigned-{head[:12]}{'-dirty' if dirty else ''}.dmg"


def git_state(runner: Runner) -> dict[str, Any]:
    head = runner([GIT, "-C", str(ROOT), "rev-parse", "HEAD"]).stdout.strip()
    status = runner([GIT, "-C", str(ROOT), "status", "--porcelain"]).stdout
    return {"head": head, "head12": head[:12], "dirty": bool(status.strip())}


def app_manifest(app: Path) -> dict[str, Any]:
    path = app / "Contents" / "Resources" / "studio" / "source-manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise DmgError(f"app has no readable source-manifest.json: {error}") from error
    if not isinstance(manifest, dict):
        raise DmgError("app source-manifest.json is not an object")
    return manifest


def app_git_state(manifest: dict[str, Any], checkout: dict[str, Any], allow_dirty: bool) -> dict[str, Any]:
    """The git state the app was built from, checked against this checkout.

    The image's name and label come from the app's own record, never from the
    checkout, so they cannot describe a later commit or a cleaned tree. The
    record must name this checkout's HEAD, and the app's source hashes must
    equal the checkout's files.
    """
    recorded = manifest.get("git")
    if (
        not isinstance(recorded, dict)
        or not isinstance(recorded.get("head"), str)
        or len(recorded["head"]) != 40
        or not isinstance(recorded.get("dirty"), bool)
    ):
        raise DmgError("the app records no git state; rebuild it with this checkout's build_app.py")
    if recorded["head"] != checkout["head"]:
        raise DmgError(
            f"the app was built from {recorded['head'][:12]}, but this checkout is at "
            f"{checkout['head'][:12]}; package it from the checkout that built it"
        )
    sources = manifest.get("sources")
    if not isinstance(sources, dict) or set(sources) != set(build_app.SOURCE_FILES):
        raise DmgError("the app's source manifest does not list the Studio sources")
    changed = sorted(
        name for name in build_app.SOURCE_FILES
        if not (ROOT / name).is_file() or build_app.sha256(ROOT / name) != sources[name]
    )
    if changed:
        raise DmgError(f"the app's sources differ from this checkout: {', '.join(changed[:5])}")
    if (recorded["dirty"] or checkout["dirty"]) and not allow_dirty:
        which = "the app was built from" if recorded["dirty"] else "packaging from"
        raise DmgError(f"refusing: {which} a dirty checkout; commit first or pass --allow-dirty")
    return {"head": recorded["head"], "head12": recorded["head"][:12], "dirty": recorded["dirty"]}


def signing_kind(app: Path, runner: Runner) -> dict[str, Any]:
    """Classify the app's existing signature; the image itself is never signed."""
    completed = runner([CODESIGN, "-dv", "--verbose=4", str(app)], check=False)
    detail = completed.stderr + completed.stdout
    if completed.returncode != 0:
        kind = "unsigned"
    elif "Authority=Developer ID Application" in detail:
        kind = "developer-id"
    elif "Signature=adhoc" in detail:
        kind = "linker-signed" if "linker-signed" in detail else "adhoc"
    else:
        kind = "identity"
    # The sealed main executable's code directory hash: the app's code identity.
    cdhash = re.search(r"^CDHash=([0-9a-f]{40})$", detail, re.MULTILINE)
    return {
        "kind": kind,
        "cdhash": cdhash.group(1) if cdhash else None,
        "codesign": detail.strip()[-1500:],
    }


def tool_versions(runner: Runner) -> dict[str, str]:
    return {
        "sw_vers": runner([SW_VERS]).stdout.strip(),
        "python": sys.version.split()[0],
    }


def check_app(app: Path) -> dict[str, Any]:
    if app.is_symlink() or not app.is_dir() or app.suffix != ".app":
        raise DmgError(f"--app must be a built .app directory: {app}")
    plist = app / "Contents" / "Info.plist"
    if not plist.is_file():
        raise DmgError(f"app has no Contents/Info.plist: {app}")
    with plist.open("rb") as source:
        info = plistlib.load(source)
    if info.get("CFBundleName") != "Seeknal Studio":
        raise DmgError(f"app is not Seeknal Studio: CFBundleName={info.get('CFBundleName')!r}")
    if not info.get("CFBundleShortVersionString"):
        raise DmgError("app Info.plist has no CFBundleShortVersionString")
    return info


def check_outputs(output_dir: Path, name: str) -> tuple[Path, Path, Path]:
    for forbidden in FORBIDDEN_OUTPUTS:
        if inside(output_dir, forbidden):
            raise DmgError(f"--output-dir must not be under {forbidden}: {output_dir}")
    dmg = output_dir / name
    outputs = (dmg, dmg.with_name(name + ".sha256"), dmg.with_name(name + ".manifest.json"))
    existing = [str(path) for path in outputs if os.path.lexists(path)]
    if existing:
        raise DmgError(f"refusing to overwrite existing output: {existing[0]}")
    return outputs


def image_size_mb(app: Path, runner: Runner) -> int:
    kilobytes = int(runner([DU, "-sk", str(app)]).stdout.split()[0])
    return math.ceil(kilobytes * SIZE_FACTOR / 1024) + SIZE_MARGIN_MB


def detach(mountpoint: Path, runner: Runner) -> None:
    """Detach, retrying once with -force; raise if the image stays attached."""
    try:
        runner([HDIUTIL, "detach", str(mountpoint)])
    except DmgError:
        time.sleep(2)
        runner([HDIUTIL, "detach", "-force", str(mountpoint)])


def publish(source: Path, target: Path) -> None:
    # A hard link fails rather than replacing a file that appeared meanwhile.
    try:
        os.link(source, target)
    except FileExistsError as error:
        raise DmgError(f"refusing to overwrite existing output: {target}") from error
    except OSError as error:
        raise DmgError(f"cannot publish {target.name} into {target.parent}: {error}") from error
    source.unlink()


def build_dmg(
    app: Path,
    output_dir: Path,
    *,
    image_format: str = "ULFO",
    allow_dirty: bool = False,
    runner: Runner = run_tool,
) -> Path:
    started = time.monotonic()
    app = build_app.output_path(app)
    output_dir = build_app.output_path(output_dir)
    if image_format not in FORMATS:
        raise DmgError(f"unsupported image format {image_format}; choose one of {', '.join(FORMATS)}")
    info = check_app(app)
    version = str(info["CFBundleShortVersionString"])
    bundle_id = str(info.get("CFBundleIdentifier", ""))
    checkout = git_state(runner)
    git = app_git_state(app_manifest(app), checkout, allow_dirty)
    name = artifact_name(version, git["head"], git["dirty"])
    dmg, checksum_path, manifest_path = check_outputs(output_dir, name)

    app_digest, app_files = build_app.tree_sha256(app)
    source_manifest = app / "Contents" / "Resources" / "studio" / "source-manifest.json"
    signing = signing_kind(app, runner)
    size_mb = image_size_mb(app, runner)
    volume_name = f"Seeknal Studio {version}"
    timings: dict[str, float] = {}

    output_dir.mkdir(parents=True, exist_ok=True)
    # On the output volume, so the finished image is published by a link, not a copy.
    work = Path(tempfile.mkdtemp(prefix=".dmg-build-", dir=output_dir))
    # The mountpoint stays in the private temporary directory: diskimages-helper
    # refuses (EACCES) to mount on a directory of an external volume.
    mount_root = Path(tempfile.mkdtemp(prefix="seeknal-dmg-mnt-"))
    mountpoint = mount_root / "mnt"
    attached = False
    try:
        rw_image = work / "rw.dmg"
        step = time.monotonic()
        runner([
            HDIUTIL, "create", "-size", f"{size_mb}m", "-fs", FILESYSTEM,
            "-volname", volume_name, "-layout", LAYOUT, str(rw_image),
        ])
        timings["create"] = round(time.monotonic() - step, 1)

        mountpoint.mkdir()
        runner([
            HDIUTIL, "attach", "-nobrowse", "-noautoopen", "-noverify",
            "-mountpoint", str(mountpoint), str(rw_image),
        ])
        attached = True
        step = time.monotonic()
        runner([DITTO, str(app), str(mountpoint / APP_NAME)])
        os.symlink("/Applications", mountpoint / "Applications")
        shutil.rmtree(mountpoint / ".fseventsd", ignore_errors=True)
        timings["copy"] = round(time.monotonic() - step, 1)
        # Check the volume before it is frozen: exactly the app and the link, same
        # content. fseventsd may recreate its directory, and macOS may add .Trashes.
        entries = sorted(name for name in os.listdir(mountpoint) if name not in SYSTEM_VOLUME_ENTRIES)
        if entries != ["Applications", APP_NAME]:
            raise DmgError(f"image volume holds unexpected entries: {entries}")
        mounted_digest, _ = build_app.tree_sha256(mountpoint / APP_NAME)
        if mounted_digest != app_digest:
            raise DmgError("the app copied into the image differs from the source app")
        detach(mountpoint, runner)
        attached = False

        final = work / name
        step = time.monotonic()
        runner([HDIUTIL, "convert", str(rw_image), "-format", image_format, "-o", str(final)])
        timings["convert"] = round(time.monotonic() - step, 1)
        rw_image.unlink()
        step = time.monotonic()
        runner([HDIUTIL, "verify", str(final)])
        timings["verify"] = round(time.monotonic() - step, 1)
        image_info = plistlib.loads(
            runner([HDIUTIL, "imageinfo", "-plist", str(final)]).stdout.encode()
        )
        if image_info.get("Format") != image_format:
            raise DmgError(f"converted image is {image_info.get('Format')}, expected {image_format}")

        dmg_sha256 = build_app.sha256(final)
        checksum = work / checksum_path.name
        checksum.write_text(f"{dmg_sha256}  {name}\n")
        timings["total"] = round(time.monotonic() - started, 1)
        manifest = {
            "schema_version": 1,
            "artifact": name,
            "dmg": {
                "sha256": dmg_sha256,
                "size_bytes": final.stat().st_size,
                "format": image_format,
                "format_description": image_info.get("Format Description"),
                "filesystem": FILESYSTEM,
                "layout": LAYOUT,
                "volume_name": volume_name,
                "volume_entries": entries,
                "image_size_mb": size_mb,
                "signed": False,
                "notarized": False,
            },
            "app": {
                "source": str(app),
                "bundle_id": bundle_id,
                "version": version,
                "tree_sha256": app_digest,
                "file_count": app_files,
                "source_manifest_sha256": (
                    build_app.sha256(source_manifest) if source_manifest.is_file() else None
                ),
                "signing": signing,
            },
            # "head" and "dirty" are the app's own build record; "checkout" is
            # the state of the tree build_dmg.py ran from.
            "git": {
                **git,
                "allow_dirty": allow_dirty,
                "source": "app source-manifest.json",
                "checkout": checkout,
            },
            "tools": tool_versions(runner),
            # A dmg is not byte-reproducible (volume UUIDs and timestamps); its
            # content is: the image's app tree digest equals the built app's.
            "determinism": "content: mounted app tree_sha256 equals app.tree_sha256",
            "seconds": timings,
        }
        manifest_file = work / manifest_path.name
        manifest_file.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

        published: list[Path] = []
        try:
            for source, target in ((final, dmg), (checksum, checksum_path), (manifest_file, manifest_path)):
                publish(source, target)
                published.append(target)
        except BaseException:
            for target in published:
                target.unlink(missing_ok=True)
            raise
    finally:
        if attached:
            try:
                detach(mountpoint, runner)
            except DmgError as error:
                # Never delete the work directories while the image is still attached.
                print(f"ERROR: {error}; image still attached at {mountpoint}", file=sys.stderr)
                raise
        shutil.rmtree(work, ignore_errors=True)
        # rmdir, not rmtree: a volume that is somehow still mounted there is never emptied.
        for directory in (mountpoint, mount_root):
            try:
                directory.rmdir()
            except OSError:
                pass
    return dmg


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, help="built Seeknal Studio .app to package")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="directory for the .dmg, .sha256 and manifest (default: dist/installers); "
        "existing outputs are never overwritten",
    )
    parser.add_argument("--format", default="ULFO", choices=FORMATS, help="compressed image format")
    parser.add_argument(
        "--allow-dirty", action="store_true",
        help="package from a checkout with uncommitted changes, or an app built from one "
        "(recorded in the manifest; such an app's image name ends in -dirty)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        dmg = build_dmg(
            Path(args.app),
            Path(args.output_dir),
            image_format=args.format,
            allow_dirty=args.allow_dirty,
        )
    except DmgError as error:
        raise SystemExit(str(error)) from error
    print(f"Built {dmg}\nThe image and the app inside it are not signed or notarized.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
