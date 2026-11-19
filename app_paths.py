#!/usr/bin/env python3
"""Per-user locations for Studio state; an app bundle is only ever read."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Optional, Union


def studio_support_dir() -> Path:
    # Path.home() honours HOME, so a test or harness HOME isolates everything.
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Seeknal Studio"
    return Path.home() / ".config" / "seeknal-studio"


def _bundle_component(path: Path) -> bool:
    parts = path.parts
    for index, part in enumerate(parts):
        if not part.lower().endswith(".app"):
            continue
        following = parts[index + 1] if index + 1 < len(parts) else None
        # X.app/Contents/... is sealed code; anything else in a bundle
        # directory breaks the seal too ("unsealed contents in bundle root").
        # By name alone only on macOS, where X.app/Contents is always a bundle
        # (and refusing a path not created yet is the safe answer); elsewhere a
        # folder of that name is an ordinary folder unless it holds Contents.
        if sys.platform == "darwin" and following is not None and following.lower() == "contents":
            return True
        if (Path(*parts[: index + 1]) / "Contents").is_dir():
            return True
    return False


INSIDE_BUNDLE = "the path is inside an application bundle"


def app_bundle_refusal(path: Union[str, Path]) -> Optional[str]:
    """Why *path* must not be used as writable Studio state, or None when it may.

    A path that cannot be checked (an unreadable parent, a link loop) is
    refused rather than assumed to be outside a bundle.
    """
    try:
        absolute = Path(os.path.abspath(Path(path).expanduser()))
        inside = _bundle_component(absolute) or _bundle_component(absolute.resolve())
    except (OSError, RuntimeError) as error:
        return f"cannot check whether {path} is inside an application bundle: {error}"
    return INSIDE_BUNDLE if inside else None


def inside_app_bundle(path: Union[str, Path]) -> bool:
    """True when *path*, as given or after resolving links, is in a macOS app
    bundle, or when that cannot be checked (see app_bundle_refusal)."""
    return app_bundle_refusal(path) is not None


def _raise(error: OSError) -> None:
    raise error


def _copy_template(template: Path, destination: Path) -> None:
    # An unreadable directory must fail the copy, not silently shorten it.
    for directory, names, files in os.walk(template, onerror=_raise):
        source_dir = Path(directory)
        target_dir = destination / source_dir.relative_to(template)
        for name in names:
            if (source_dir / name).is_symlink():
                raise RuntimeError(f"bundled demo must not contain a symlink: {source_dir / name}")
            (target_dir / name).mkdir()
        for name in files:
            source = source_dir / name
            if not stat.S_ISREG(os.lstat(source).st_mode):
                raise RuntimeError(f"bundled demo must contain only regular files: {source}")
            # copyfile, not copy2: a read-only bundle's modes must not carry over.
            shutil.copyfile(source, target_dir / name, follow_symlinks=False)


def ensure_user_demo(template: Path, destination: Optional[Path] = None) -> Path:
    """Return the user's writable demo, copying the bundled template on first use.

    An existing copy is used as it is and never refreshed, also when a newer
    app ships a changed template: it holds the user's edits and run outputs.
    Removing the folder makes the next launch copy the current template.
    """
    destination = destination or studio_support_dir() / "Demo"
    if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
        raise RuntimeError(f"demo project path is unsafe: {destination}")
    if destination.is_dir():
        return destination
    if template.is_symlink() or not template.is_dir():
        raise RuntimeError(f"bundled demo is missing: {template}")
    parent = destination.parent
    if parent.is_symlink():
        raise RuntimeError(f"private Studio state path is unsafe: {parent}")
    temporary: Optional[Path] = None
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=f".{destination.name}.tmp-", dir=parent))
        _copy_template(template, temporary)
        try:
            os.rename(temporary, destination)
            temporary = None
        except OSError:
            # Another first launch won the race; its copy is equally fresh.
            if destination.is_symlink() or not destination.is_dir():
                raise
    except OSError as error:
        raise RuntimeError(f"cannot copy the demo project to {destination}: {error}") from error
    finally:
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)
    return destination
