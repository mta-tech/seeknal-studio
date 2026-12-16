#!/usr/bin/env python3
"""Build the unsigned Seeknal Studio v1 macOS application with its own relocatable runtime."""

from __future__ import annotations

import argparse
import csv
from email.parser import HeaderParser
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import plistlib
import pwd
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import BinaryIO, Mapping, cast

import macos_signing
from macos_signing import AD_HOC_IDENTITY, RELEASE_BUNDLE_ID, SigningError
from runtime_resolver import (
    BUNDLED_SCHEMA_VERSION,
    LOCK,
    SUPPORTED_SEEKNAL_VERSION,
    RuntimeInfo,
    RuntimeResolutionError,
    distributions_digest,
    find_uv,
    locked_pins,
    resolve_runtime,
    runtime_identity,
)


ROOT = Path(__file__).resolve().parent
DEFAULT_DESTINATION = ROOT / "dist" / "Seeknal Studio.app"
VERSION = "1.0.1"
# Declared, not tested: the manifest's verified_on names the build machine's macOS.
MINIMUM_SYSTEM_VERSION = "15.0"
PYTHON_VERSION = "3.11.11"
PYTHON_BUILD_NAME = f"cpython-{PYTHON_VERSION}-macos-aarch64-none"
LOCK_NAME = LOCK.name
BUILD_PATH = "/usr/bin:/bin"
GIT = "/usr/bin/git"
# python-build-standalone's own placeholder prefix; uv rewrites it to its
# install directory, which must not ship inside the bundle.
STANDALONE_PREFIX = "/install"
LIBPYTHON_ID = "@executable_path/../lib/libpython3.11.dylib"
BYTECODE_MODE = "unchecked-hash"
# Packaging inputs, relative to ROOT: the C launcher's build recipe (beside
# launcher.c), the committed placeholder icon and the per-role entitlements.
LAUNCHER_BUILDER = Path("packaging/macos/launcher/build_launcher.py")
APP_ICON = Path("packaging/macos/AppIcon.icns")
ENTITLEMENTS_DIR = Path("packaging/macos/entitlements")
DISTRIBUTIONS = {
    "none": "unsigned-bundled-runtime",
    "ad-hoc": "unsigned-adhoc-bundled-runtime",
    "developer-id": "developer-id-bundled-runtime",
    "apple-development": "development-signed-bundled-runtime",
    "apple-distribution": "distribution-signed-bundled-runtime",
    "other": "identity-signed-bundled-runtime",
}
SOURCE_FILES = (
    "server.py",
    "engine_bridge.py",
    'agent_runtime.py',
    'agent_worker.py',
    "project_service.py",
    "environment_service.py",
    "repl_service.py",
    "repl_worker.py",
    "seeknal_job.py",
    "sql_guard.py",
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
    "studio_scope.py",
    "app_paths.py",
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
# Every variable of the bundled CPython 3.11 that selects code or paths.
# PYTHONEXECUTABLE and __PYVENV_LAUNCHER__ move sys.prefix even under -E and
# -I, so they are unset rather than left to a flag. server.py applies the
# stricter PYTHON* allowlist (runtime_resolver.PYTHON_ENV_ALLOWED) to children.
UNSET_PYTHON_ENV = (
    "PYTHONHOME PYTHONPATH PYTHONSTARTUP PYTHONUSERBASE PYTHONEXECUTABLE "
    "PYTHONPLATLIBDIR PYTHONINSPECT PYTHONSAFEPATH PYTHONWARNINGS PYTHONBREAKPOINT "
    "PYTHONPYCACHEPREFIX PYTHONCASEOK __PYVENV_LAUNCHER__ VIRTUAL_ENV"
)
# Variables that select native code or what it loads. dyld honours DYLD_* in
# any child that is neither hardened nor SIP-protected (a wheel's helper
# executable, a user's tool), LD_LIBRARY_PATH reaches tools that read it, and
# OpenSSL's variables load another config, provider modules or engines, or
# write every TLS session key to a file.
UNSET_NATIVE_ENV = "LD_LIBRARY_PATH OPENSSL_CONF OPENSSL_MODULES OPENSSL_ENGINES SSLKEYLOGFILE"
UNSET_NATIVE_PREFIXES = ("DYLD_",)
# The app's runtime is fixed by its bundle; launch.py hands the bundled python
# to its own service, so no inherited runtime selection is ever needed.
UNSET_RUNTIME_SELECTION = (
    "SEEKNAL_RUNTIME_PYTHON SEEKNAL_SIGNAL SEEKNAL_STUDIO_RUNTIME_CONFIG SEEKNAL_WEBFRAME"
)
# Contents/MacOS holds the compiled launcher (packaging/macos/launcher), whose
# launcher_env.h is generated from the lists above: UNSET_PYTHON_ENV,
# UNSET_NATIVE_ENV and UNSET_RUNTIME_SELECTION by name, UNSET_NATIVE_PREFIXES
# by prefix. The shim and console scripts unset the first two by name; a shell
# cannot unset by prefix and need not: macOS purges DYLD_* whenever it
# executes the SIP-protected /bin/sh, so no shim child ever sees them.
# The shim and console scripts stay shell: $0 is resolved through
# /bin/realpath, whose failure stops the script, and the runtime directories
# are cut from it by parameter expansion alone, so neither an empty directory
# nor a shadowed cd or pwd can move an exec target. Before each exec the scripts run only special builtins
# and /bin/realpath. -p stops macOS /bin/sh (bash 3.2) importing exported
# functions and SHELLOPTS, whose xtrace would run PS4 command substitutions
# from the caller's environment. They keep the environment (PYTHONUNBUFFERED
# keeps job logs streaming) and unset only the variables that select other
# code. -P keeps the caller's working directory (usually a project with its
# own modules) off sys.path, exactly like an installed console script.
SEEKNAL_SHIM = f"""#!/bin/sh -p
unset {UNSET_PYTHON_ENV} {UNSET_NATIVE_ENV}
SELF="$(/bin/realpath -- "$0")" || exit 1
RUNTIME="${{SELF%/*}}"
RUNTIME="${{RUNTIME%/*}}"
exec "$RUNTIME/python/bin/python3.11" -s -B -P -c 'import sys; from seeknal.cli.main import main; sys.argv[0]="seeknal"; sys.exit(main())' "$@"
"""
# A sh/Python polyglot: console scripts find the interpreter beside themselves.
SCRIPT_TRAMPOLINE = (
    "#!/bin/sh -p\n"
    f"'''unset' {UNSET_PYTHON_ENV} {UNSET_NATIVE_ENV}; "
    "SELF=\"$(/bin/realpath -- \"$0\")\" || exit 1; "
    "exec \"${SELF%/*}/python3.11\" -s -B \"$0\" \"$@\"\n"
    "' '''\n"
)
SITE_PACKAGES = "python/lib/python3.11/site-packages"
# The reviewed runtime prune list: (glob relative to Contents/Resources/runtime,
# why nothing Studio, Seeknal or a user pipeline runs can load it). It is
# applied after the locked install and before bytecode, signing and sealing,
# so Gatekeeper's first-launch scan has fewer files and Mach-O to check. Whole
# distributions are never pruned: every dist-info stays, so the resolver's
# name==version digest and count are unchanged. Every rule must still match
# something, so a CPython or wheel upgrade forces this list to be reviewed.
# Deliberately kept: python/include (uv builds sdists for Python nodes against
# it), package headers and Cython sources (numpy.get_include(), cffi), *.pyi
# stubs (editor completion), ensurepip (python -m venv) and __pycache__.
TEST_SUITE = "package test suite: run by pytest only, never imported at runtime"
RUNTIME_PRUNE: tuple[tuple[str, str], ...] = (
    (f"{SITE_PACKAGES}/**/tests", TEST_SUITE),
    (f"{SITE_PACKAGES}/**/test", TEST_SUITE),
    (f"{SITE_PACKAGES}/numpy/_core/_*_tests.cpython-311-darwin.so",
     "numpy's compiled test helpers, imported only by its test suite and conftest"),
    (f"{SITE_PACKAGES}/pyarrow/_pyarrow_cpp_tests.cpython-311-darwin.so",
     "pyarrow's C++ test bindings, imported only by its test suite"),
    ("python/lib/python3.11/lib-dynload/_testclinic.cpython-311-darwin.so",
     "CPython's Argument Clinic test module"),
    ("python/lib/python3.11/tkinter", "Tk GUI bindings: Studio's UI is Webframe and jobs are headless"),
    ("python/lib/python3.11/idlelib", "the IDLE editor (Tk)"),
    ("python/lib/python3.11/turtledemo", "turtle graphics demos (Tk)"),
    ("python/lib/python3.11/turtle.py", "turtle graphics (Tk)"),
    ("python/lib/tcl8.6", "Tcl script library, loaded only by tkinter"),
    ("python/lib/tcl8", "Tcl modules, loaded only by tkinter"),
    ("python/lib/tk8.6", "Tk script library, loaded only by tkinter"),
    ("python/lib/itcl4.2.2", "Tcl [incr Tcl] extension, loaded only by tkinter"),
    ("python/lib/thread2.8.7", "Tcl thread extension, loaded only by tkinter"),
    ("python/bin/idle3", "IDLE launcher script (Tk)"),
    ("python/bin/idle3.11", "IDLE launcher script (Tk)"),
    ("python/lib/python3.11/lib2to3", "the deprecated 2to3 converter; nothing imports lib2to3"),
    ("python/bin/2to3", "2to3 launcher script"),
    ("python/bin/2to3-3.11", "2to3 launcher script"),
    ("python/share/man", "manual pages"),
)
# Matches of the rules above that stay: jedi's bundled type stubs describe real
# modules named ``test`` (django.test, braintree.test) for editor completion.
RUNTIME_PRUNE_KEEP = (f"{SITE_PACKAGES}/jedi/third_party",)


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


def command_output(argv: list[str], environment: Mapping[str, str] | None = None) -> str:
    try:
        completed = subprocess.run(
            argv,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
            env=None if environment is None else dict(environment),
        )
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", "") or str(error)
        raise BuildError(f"{Path(argv[0]).name} failed: {detail.strip()}") from error
    return completed.stdout.strip()


def run_build_step(argv: list[str], environment: Mapping[str, str]) -> None:
    completed = subprocess.run(
        argv, capture_output=True, text=True, timeout=1800, env=dict(environment)
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()[-2000:]
        raise BuildError(f"runtime staging step {' '.join(argv[1:4])} failed: {detail}")


def symlink_component(root: Path, relative: str) -> Path | None:
    current = root
    if current.is_symlink():
        return current
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            return current
    return None


def default_python_build(uv: Path) -> Path:
    """Locate the pinned uv-managed standalone CPython without downloading it."""
    python_dir = Path(command_output([str(uv), "--no-config", "python", "dir"]))
    candidate = python_dir / PYTHON_BUILD_NAME
    if not candidate.is_dir():
        raise BuildError(
            f"pinned standalone CPython {PYTHON_VERSION} is missing: {candidate}; "
            f"install it with `uv python install {PYTHON_VERSION}` or pass --python-build"
        )
    return candidate


CONDA_ROOTS = ("miniconda", "anaconda", "miniforge", "mambaforge")
# Characters a shell-quoted or plist-embedded path cannot carry safely.
UNSAFE_PATH_CHARACTERS = ("'", '"', "\\", "$", "\n")


def check_python_build(python_build: Path) -> Path:
    """Require a relocatable python-build-standalone tree, never a venv or conda."""
    parts = {
        part.lower()
        for path in (python_build, Path(os.path.realpath(python_build)))
        for part in path.parts
    }
    if (
        any(part.startswith(CONDA_ROOTS) for part in parts)
        or (python_build / "conda-meta").exists()
    ):
        raise BuildError(f"a conda interpreter cannot be bundled: {python_build}")
    if (python_build / "pyvenv.cfg").exists():
        raise BuildError(
            f"a virtualenv cannot be bundled (its pyvenv.cfg home is absolute): {python_build}"
        )
    python = python_build / "bin" / "python3.11"
    for required in (python, python_build / "lib" / "libpython3.11.dylib"):
        if required.is_symlink() or not required.is_file():
            raise BuildError(f"standalone CPython layout requires a real file: {required}")
    if not os.access(python, os.X_OK) or not is_arm64_macho(python):
        raise BuildError(f"bundled python is not a thin arm64 Mach-O executable: {python}")
    return python


def check_release_identity(bundle_id: str, sign_identity: str | None) -> None:
    """Allow only ad-hoc signing (or none) while the bundle id looks like a placeholder."""
    try:
        macos_signing.check_release_identity(bundle_id, sign_identity)
    except SigningError as error:
        raise BuildError(str(error)) from error


def check_packaging_inputs(entitlements_dir: Path, sign_identity: str | None) -> dict[str, Path]:
    """Require the launcher recipe, the clang it needs, the icon and the entitlements."""
    launcher_builder = ROOT / LAUNCHER_BUILDER
    for required in (launcher_builder, launcher_builder.parent / "launcher.c"):
        if required.is_symlink() or not required.is_file():
            raise BuildError(f"launcher source is missing: {required.relative_to(ROOT)}")
    try:
        command_output(["/usr/bin/xcrun", "--sdk", "macosx", "--find", "clang"], {"PATH": BUILD_PATH})
    except BuildError as error:
        raise BuildError(f"the Command Line Tools clang is required for the launcher: {error}") from error
    icon = ROOT / APP_ICON
    if icon.is_symlink() or not icon.is_file():
        raise BuildError(
            f"app icon is missing: {APP_ICON} "
            "(generate it with packaging/macos/icon/make_placeholder_icon.py)"
        )
    with icon.open("rb") as source:
        if source.read(4) != b"icns":
            raise BuildError(f"app icon is not an .icns file: {APP_ICON}")
    if sign_identity is not None:
        try:
            macos_signing.load_entitlements(entitlements_dir)
        except SigningError as error:
            raise BuildError(str(error)) from error
    return {"launcher_builder": launcher_builder, "icon": icon, "entitlements_dir": entitlements_dir}


def preflight(
    destination: Path,
    environment: Mapping[str, str],
    *,
    system: str | None = None,
    architecture: str | None = None,
    python_build: Path | None = None,
    uv: Path | None = None,
    bundle_id: str = RELEASE_BUNDLE_ID,
    sign_identity: str | None = AD_HOC_IDENTITY,
    entitlements_dir: Path | None = None,
) -> dict[str, object]:
    system = sys.platform if system is None else system
    architecture = platform.machine() if architecture is None else architecture
    if system != "darwin":
        raise BuildError("Seeknal Studio v1 packaging supports macOS only")
    if architecture != "arm64":
        raise BuildError("Seeknal Studio v1 packaging supports arm64 only")
    check_release_identity(bundle_id, sign_identity)
    if destination.exists() or destination.is_symlink():
        raise BuildError(f"{destination} already exists; choose another --output path")
    unsafe = sorted({repr(character) for character in UNSAFE_PATH_CHARACTERS if character in str(destination)})
    if unsafe:
        raise BuildError(
            f"--output path must not contain {', '.join(unsafe)}: {str(destination)!r}"
        )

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

    lock = ROOT / LOCK_NAME
    if not locked_pins(lock):
        raise BuildError(f"runtime lock has no name==version pins: {lock}")

    uv_value = uv or find_uv(environment)
    if uv_value is None:
        raise BuildError("uv is required to stage the bundled runtime; pass --uv")
    try:
        uv = Path(uv_value).expanduser().resolve(strict=True)
    except OSError as error:
        raise BuildError(f"uv executable is missing: {uv_value}") from error
    if not uv.is_file() or not os.access(uv, os.X_OK):
        raise BuildError(f"uv is not executable: {uv}")
    if not is_arm64_macho(uv):
        raise BuildError(f"uv is not a thin arm64 Mach-O executable: {uv}")
    uv_version = command_output([str(uv), "--version"], {"PATH": BUILD_PATH})

    python_build = output_path(python_build or default_python_build(uv))
    if not python_build.is_dir():
        raise BuildError(f"standalone CPython build is missing: {python_build}")
    python = check_python_build(python_build)
    python_version = command_output(
        [str(python), "-I", "-c", "import platform; print(platform.python_version())"],
        {"PATH": BUILD_PATH},
    )
    if python_version != PYTHON_VERSION:
        raise BuildError(
            f"standalone CPython {PYTHON_VERSION} is required; {python_build} is {python_version}"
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
    packaging = check_packaging_inputs(
        output_path(entitlements_dir) if entitlements_dir else ROOT / ENTITLEMENTS_DIR,
        sign_identity,
    )

    return {
        **packaging,
        "python_build": python_build,
        "python_version": python_version,
        "uv": uv,
        "uv_version": uv_version,
        "lock": lock,
        "webframe": webframe,
        "system": system,
        "architecture": architecture,
    }


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def copy_python_tree(source: Path, target: Path) -> None:
    """Copy a standalone CPython tree with no symlinks and no stale bytecode.

    Internal file links (python, python3, pydoc3, ...) become regular copies,
    internal directory links are dropped, and any link out of the tree fails.
    """
    real_source = Path(os.path.realpath(source))
    for directory, directories, files in os.walk(source):
        current = Path(directory)
        relative = current.relative_to(source)
        (target / relative).mkdir(parents=True, exist_ok=True)
        kept = []
        for name in sorted(directories):
            path = current / name
            if path.is_symlink():
                if not _inside(Path(os.path.realpath(path)), real_source):
                    raise BuildError(f"Python build symlink points outside the build: {path}")
            elif name != "__pycache__":
                kept.append(name)
        directories[:] = kept
        for name in sorted(files):
            path = current / name
            if path.is_symlink():
                resolved = Path(os.path.realpath(path))
                if not _inside(resolved, real_source):
                    raise BuildError(f"Python build symlink points outside the build: {path}")
                if not resolved.is_file():
                    raise BuildError(f"Python build symlink target is not a file: {path}")
                path = resolved
            elif not path.is_file():
                raise BuildError(f"Python build contains an unsupported file: {path}")
            shutil.copyfile(path, target / relative / name)
            shutil.copymode(path, target / relative / name)


def installed_pins(site_packages: Path) -> set[str]:
    pins = set()
    for metadata in site_packages.glob("*.dist-info/METADATA"):
        headers = HeaderParser().parsestr(metadata.read_text(encoding="utf-8", errors="replace"))
        name = re.sub(r"[-_.]+", "-", headers.get("Name", "")).lower()
        pins.add(f"{name}=={headers.get('Version', '')}")
    return pins


def relocate_python_build(python_root: Path, python_build: Path) -> None:
    """Remove the install path uv wrote into sysconfig data and libpython's id."""
    prefixes = sorted({str(python_build), os.path.realpath(python_build)}, key=len, reverse=True)
    for sysconfig in (python_root / "lib" / "python3.11").glob("_sysconfigdata_*.py"):
        text = sysconfig.read_text(encoding="utf-8")
        for prefix in prefixes:
            text = text.replace(prefix, STANDALONE_PREFIX)
        sysconfig.write_text(text, encoding="utf-8")
    library = python_root / "lib" / "libpython3.11.dylib"
    environment = {"PATH": BUILD_PATH}
    if command_output(["otool", "-D", str(library)], environment).splitlines()[-1] != LIBPYTHON_ID:
        run_build_step(["install_name_tool", "-id", LIBPYTHON_ID, str(library)], environment)
        # Changing a load command invalidates the linker's ad-hoc signature.
        run_build_step(["codesign", "--force", "--sign", "-", str(library)], environment)


def rewrite_console_scripts(bin_dir: Path, python: Path) -> list[str]:
    """Replace shebangs naming the staged interpreter with a relocatable trampoline.

    uv writes ``#!<python>`` or, for long or spaced paths, a sh polyglot whose
    exec line quotes the interpreter; only those exact headers are rewritten,
    for the lexical and the symlink-free spelling of the interpreter path.
    """
    spellings = sorted({str(python), os.path.realpath(python)})
    headers = [
        header
        for spelling in spellings
        for header in (
            f"#!/bin/sh\n'''exec' '{spelling}' \"$0\" \"$@\"\n' '''\n".encode(),
            f"#!{spelling}\n".encode(),
        )
    ]
    rewritten = []
    for script in sorted(bin_dir.iterdir()):
        if script.is_symlink() or not script.is_file():
            continue
        content = script.read_bytes()
        for header in headers:
            if content.startswith(header):
                script.write_bytes(SCRIPT_TRAMPOLINE.encode() + content[len(header):])
                rewritten.append(script.name)
                break
    stale = [
        script.name
        for script in sorted(bin_dir.iterdir())
        if script.is_file()
        and any(spelling.encode() in script.read_bytes() for spelling in spellings)
    ]
    if stale:
        raise BuildError(f"console scripts still name the staging python: {stale}")
    return rewritten


def drop_record_rows(site_packages: Path, pruned: list[Path]) -> int:
    """Drop RECORD rows naming a pruned path; every other byte of RECORD stays."""
    removed = {os.path.normpath(path) for path in pruned}
    dropped = 0
    for record in sorted(site_packages.glob("*.dist-info/RECORD")):
        lines = record.read_bytes().decode("utf-8").splitlines(keepends=True)
        kept = []
        for line in lines:
            row = next(csv.reader([line.rstrip("\r\n")]), [])
            target = Path(os.path.normpath(site_packages / row[0])) if row else None
            if target is not None and any(
                str(path) in removed for path in (target, *target.parents)
            ):
                dropped += 1
            else:
                kept.append(line)
        if len(kept) != len(lines):
            record.write_bytes("".join(kept).encode("utf-8"))
    return dropped


def prune_runtime(
    runtime_root: Path,
    rules: tuple[tuple[str, str], ...] | None = None,
    keep: tuple[str, ...] = RUNTIME_PRUNE_KEEP,
) -> dict[str, object]:
    """Delete RUNTIME_PRUNE's matches from a staged runtime; return the manifest record.

    Rules run in order, each on the tree the earlier ones left, and a match
    inside another match of the same rule goes with it, so nothing is counted
    twice. A rule matching nothing, a symlink, a path outside the runtime or
    distribution metadata fails the build before that rule deletes anything.
    """
    rules = RUNTIME_PRUNE if rules is None else rules
    runtime_root = Path(os.path.realpath(runtime_root))
    kept = [runtime_root / prefix for prefix in keep]
    pruned: list[Path] = []
    records = []
    for pattern, reason in rules:
        matches: list[Path] = []
        for path in sorted(runtime_root.glob(pattern)):
            if any(path == root or root in path.parents for root in kept):
                continue
            if any(match in path.parents for match in matches):
                continue
            relative = path.relative_to(runtime_root)
            if any(part.endswith(".dist-info") for part in relative.parts):
                raise BuildError(f"runtime prune rule {pattern!r} reaches distribution metadata: {relative}")
            if path.is_symlink() or not _inside(Path(os.path.realpath(path)), runtime_root):
                raise BuildError(f"runtime prune rule {pattern!r} matches a symlink: {relative}")
            matches.append(path)
        if not matches:
            raise BuildError(f"runtime prune rule matched nothing (review RUNTIME_PRUNE): {pattern}")
        files = []
        for match in matches:
            for path in [match] if not match.is_dir() else sorted(match.rglob("*")):
                if path.is_symlink():
                    raise BuildError(
                        f"runtime prune rule {pattern!r} matches a symlink: {path.relative_to(runtime_root)}"
                    )
                if path.is_file():
                    files.append(path)
        records.append({
            "pattern": pattern,
            "reason": reason,
            "paths": len(matches),
            "files": len(files),
            "bytes": sum(path.stat().st_size for path in files),
            "macho_files": sum(macho_minos(path) is not None for path in files),
        })
        for match in matches:
            if match.is_dir():
                shutil.rmtree(match)
            else:
                match.unlink()
        pruned.extend(matches)
    return {
        "rules": records,
        "files": sum(record["files"] for record in records),
        "bytes": sum(record["bytes"] for record in records),
        "macho_files": sum(record["macho_files"] for record in records),
        "record_rows_dropped": drop_record_rows(runtime_root / SITE_PACKAGES, pruned),
    }


def write_runtime_config(
    config: Path, *, lock_sha256: str, distributions_sha256: str, distribution_count: int
) -> None:
    payload = {
        "schema_version": BUNDLED_SCHEMA_VERSION,
        "kind": "bundled",
        "runtime_root": "../../runtime",
        "python": "python/bin/python3.11",
        "uv": "tools/uv",
        "seeknal_shim": "tools/seeknal",
        "lock_sha256": lock_sha256,
        "distributions_sha256": distributions_sha256,
        "distribution_count": distribution_count,
        "expected_seeknal_version": SUPPORTED_SEEKNAL_VERSION,
    }
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _thin_macho_minos(source: BinaryIO, offset: int) -> list[tuple[int, int, int]]:
    source.seek(offset)
    header = source.read(32)
    if len(header) < 28:
        return []
    magic = struct.unpack_from("<I", header)[0]
    if magic not in (0xFEEDFACF, 0xFEEDFACE):
        return []
    ncmds, sizeofcmds = struct.unpack_from("<II", header, 16)
    source.seek(offset + (32 if magic == 0xFEEDFACF else 28))
    commands = source.read(sizeofcmds)
    versions = []
    position = 0
    for _ in range(ncmds):
        if position + 16 > len(commands):
            break
        command, size = struct.unpack_from("<II", commands, position)
        if command == 0x32:  # LC_BUILD_VERSION; platform 1 is macOS
            platform_id, minos = struct.unpack_from("<II", commands, position + 8)
            if platform_id == 1:
                versions.append(minos)
        elif command == 0x24:  # LC_VERSION_MIN_MACOSX
            versions.append(struct.unpack_from("<I", commands, position + 8)[0])
        if size < 8:
            break
        position += size
    return [(value >> 16, (value >> 8) & 0xFF, value & 0xFF) for value in versions]


def macho_minos(path: Path) -> list[tuple[int, int, int]] | None:
    """Return a Mach-O file's minimum macOS versions, or None for other files."""
    with path.open("rb") as source:
        magic = source.read(4)
        if magic in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
            return _thin_macho_minos(source, 0)
        if magic not in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            return None
        count_bytes = source.read(4)
        count = struct.unpack(">I", count_bytes)[0] if len(count_bytes) == 4 else 0
        if not 0 < count < 20:  # Java class files share the fat magic
            return None
        wide = magic == b"\xca\xfe\xba\xbf"
        entries = [source.read(32 if wide else 20) for _ in range(count)]
        versions: list[tuple[int, int, int]] = []
        for entry in entries:
            offset = struct.unpack_from(">Q" if wide else ">I", entry, 8)[0]
            versions.extend(_thin_macho_minos(source, offset))
        return versions


def max_macho_minos(root: Path) -> tuple[tuple[int, int, int], int]:
    highest = (0, 0, 0)
    count = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        versions = macho_minos(path)
        if versions is None:
            continue
        count += 1
        highest = max([highest, *versions])
    return highest, count


def version_text(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in (version if version[2] else version[:2]))


def tree_sha256(root: Path) -> tuple[str, int]:
    """Digest relative paths and contents, like the package acceptance harness."""
    digest = hashlib.sha256()
    files = sorted(path for path in root.rglob("*") if path.is_file() and not path.is_symlink())
    for path in files:
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode() + b"\0" + sha256(path).encode() + b"\n")
    return digest.hexdigest(), len(files)


def home_directories() -> list[str]:
    """The builder's home, also from the password database so HOME cannot hide it."""
    homes = {str(Path.home())}
    try:
        homes.add(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass
    return sorted(home for home in homes if home and home != "/")


def files_containing(root: Path, needles: list[str]) -> list[str]:
    encoded = [needle.encode() for needle in needles if needle]
    overlap = max(len(needle) for needle in encoded) - 1
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        tail = b""
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                window = tail + chunk
                if any(needle in window for needle in encoded):
                    found.append(path.relative_to(root).as_posix())
                    break
                tail = window[-overlap:]
    return found


def stage_runtime(
    staging_runtime: Path,
    python_build: Path,
    uv: Path,
    lock: Path,
    *,
    cache_dir: Path | None = None,
) -> tuple[RuntimeInfo, dict[str, object]]:
    """Stage Contents/Resources/runtime and verify it through the resolver.

    *lock* is the packaged copy in Contents/Resources/studio; the schema-2
    config is written beside it in studio/.runtime. The uv cache always lives
    outside the bundle. RUNTIME_PRUNE is applied after the install and before
    bytecode; what it removed is returned under "pruned".
    """

    given_staging = str(staging_runtime)
    # Canonical paths, so every spelling uv or Python records can be found.
    staging_runtime = Path(os.path.realpath(staging_runtime))
    lock = Path(os.path.realpath(lock))
    python_root = staging_runtime / "python"
    python = python_root / "bin" / "python3.11"
    tools = staging_runtime / "tools"
    config = lock.parent / ".runtime" / "runtime-config.json"
    copy_python_tree(python_build, python_root)

    pins = locked_pins(lock)
    with tempfile.TemporaryDirectory(prefix="seeknal-studio-uv-cache-") as temporary:
        environment = {
            "PATH": BUILD_PATH,
            "HOME": os.environ.get("HOME") or str(Path.home()),
            "UV_CACHE_DIR": str(cache_dir or temporary),
            "UV_PYTHON_DOWNLOADS": "never",
        }
        uv_pip = [str(uv), "--no-config", "pip"]
        target = ["--python", str(python), "--break-system-packages"]
        run_build_step(
            [
                *uv_pip, "sync", *target, "--require-hashes", "--no-build",
                "--link-mode", "copy", str(lock),
            ],
            environment,
        )
        # --no-build: only hash-pinned wheels, never an sdist's build backend.
        # uv sync keeps the build's seed pip and setuptools; nothing unlocked ships.
        site_packages = python_root / "lib" / "python3.11" / "site-packages"
        extras = sorted(pin.split("==")[0] for pin in installed_pins(site_packages) - set(pins))
        if extras:
            run_build_step([*uv_pip, "uninstall", *target, *extras], environment)

    # Before bytecode, so no pruned module leaves a .pyc behind.
    pruned = prune_runtime(staging_runtime)
    relocate_python_build(python_root, python_build)
    # Isolated: -m would otherwise put the builder's cwd first on sys.path.
    run_build_step(
        [
            str(python), "-I", "-B", "-m", "compileall", "-q", "-f", "-j0",
            "--invalidation-mode", BYTECODE_MODE,
            "-s", str(python_root), "-p", "python", str(python_root / "lib"),
        ],
        {"PATH": BUILD_PATH, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    rewritten = rewrite_console_scripts(python_root / "bin", python)

    tools.mkdir()
    shutil.copyfile(uv, tools / "uv")
    (tools / "seeknal").write_text(SEEKNAL_SHIM)
    for path in [staging_runtime, *staging_runtime.rglob("*")]:
        executable = path.is_dir() or path.parent == tools or path.stat().st_mode & 0o111
        path.chmod(0o755 if executable else 0o644)

    try:
        identity = runtime_identity(python)
    except RuntimeResolutionError as error:
        raise BuildError(f"staged runtime cannot be identified: {error}") from error
    if (
        identity.distribution_count != len(pins)
        or identity.distributions_sha256 != distributions_digest(pins)
    ):
        raise BuildError(
            f"staged runtime has {identity.distribution_count} distributions that "
            f"differ from the {len(pins)} locked pins"
        )
    lock_sha256 = sha256(lock)
    write_runtime_config(
        config,
        lock_sha256=lock_sha256,
        distributions_sha256=identity.distributions_sha256,
        distribution_count=identity.distribution_count,
    )
    try:
        runtime = resolve_runtime(config_path=config, environ={})
    except RuntimeResolutionError as error:
        raise BuildError(f"staged runtime failed verification: {error}") from error
    if runtime.runtime_root != staging_runtime:
        raise BuildError(f"staged runtime resolved to another root: {runtime.runtime_root}")

    # build() repeats this over the whole bundle; failing here saves the rest.
    minos, macho_count = max_macho_minos(staging_runtime)
    check_minimum_system(minos)
    # The resolver proved the <bundle>/Contents/Resources/runtime layout, and
    # the whole-bundle scan skips this tree, so the bundle root is a needle here.
    leaked = files_containing(
        staging_runtime,
        [
            given_staging,
            str(staging_runtime),
            str(Path(given_staging).parents[2]),
            str(staging_runtime.parents[2]),
            str(python_build),
            os.path.realpath(python_build),
            str(ROOT),
            *home_directories(),
        ],
    )
    if leaked:
        raise BuildError(f"bundled runtime files embed a build or home path: {leaked[:10]}")

    # Byte digests (runtime_digests) wait until build() has signed the tree.
    return runtime, {
        "kind": "bundled",
        "python_build": python_build.name,
        "lock_sha256": lock_sha256,
        "distributions_sha256": identity.distributions_sha256,
        "distribution_count": identity.distribution_count,
        "seeknal_version": runtime.dist_version,
        "max_macho_minos": version_text(minos),
        "macho_file_count": macho_count,
        "bytecode": BYTECODE_MODE,
        "rewritten_console_scripts": len(rewritten),
        "pruned": pruned,
    }


def runtime_digests(staging_runtime: Path) -> dict[str, object]:
    """Digests of the staged runtime as shipped, so taken after signing."""
    python_root = staging_runtime / "python"
    tree_digest, file_count = tree_sha256(staging_runtime)
    return {
        "python_sha256": sha256(python_root / "bin" / "python3.11"),
        "libpython_sha256": sha256(python_root / "lib" / "libpython3.11.dylib"),
        "uv_sha256": sha256(staging_runtime / "tools" / "uv"),
        "tree_sha256": tree_digest,
        "file_count": file_count,
    }


def compile_launcher(output: Path, *, workdir: Path) -> dict[str, object]:
    """Compile Contents/MacOS's launcher with packaging/macos/launcher's recipe.

    The recipe is loaded by path: the top-level ``packaging`` name belongs to
    the PyPI distribution. Its header lists exactly UNSET_PYTHON_ENV,
    UNSET_NATIVE_ENV and UNSET_RUNTIME_SELECTION by name and
    UNSET_NATIVE_PREFIXES by prefix, and it is written under *workdir*, never
    the bundle.
    """
    path = ROOT / LAUNCHER_BUILDER
    spec = importlib.util.spec_from_file_location("seeknal_studio_build_launcher", path)
    if spec is None or spec.loader is None:
        raise BuildError(f"launcher recipe cannot be loaded: {LAUNCHER_BUILDER}")
    recipe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recipe)
    if recipe.MINIMUM_SYSTEM_VERSION != MINIMUM_SYSTEM_VERSION:
        raise BuildError(
            f"launcher recipe targets macOS {recipe.MINIMUM_SYSTEM_VERSION}, "
            f"not LSMinimumSystemVersion {MINIMUM_SYSTEM_VERSION}"
        )
    try:
        facts = recipe.compile_launcher(
            output, UNSET_PYTHON_ENV, UNSET_NATIVE_ENV, UNSET_RUNTIME_SELECTION,
            workdir=workdir, prefixes=UNSET_NATIVE_PREFIXES,
        )
    except recipe.LauncherBuildError as error:
        raise BuildError(f"launcher build failed: {error}") from error
    # Sealing the bundle re-signs the main executable, binding Info.plist and
    # CodeResources into it, so only the compiler's output can be recorded:
    # compiled_sha256 is the pre-signing binary, unlike the runtime digests.
    facts["compiled_sha256"] = facts.pop("sha256")
    return facts


def source_git_state(root: Path | None = None) -> dict[str, object] | None:
    """The checkout's HEAD and whether its tree is dirty, or None outside git.

    build_dmg.py names and labels the disk image from this record, so the
    image describes the build rather than whatever the checkout holds later.
    """
    root = ROOT if root is None else root
    environment = {"PATH": BUILD_PATH}
    if os.environ.get("HOME"):
        environment["HOME"] = os.environ["HOME"]
    try:
        head = command_output([GIT, "-C", str(root), "rev-parse", "--verify", "HEAD"], environment)
        status = command_output([GIT, "-C", str(root), "status", "--porcelain"], environment)
    except BuildError:
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        return None
    return {"head": head, "dirty": bool(status.strip())}


def check_minimum_system(minos: tuple[int, int, int]) -> None:
    minimum = tuple(int(part) for part in MINIMUM_SYSTEM_VERSION.split("."))
    if minos > (minimum + (0, 0, 0))[:3]:
        raise BuildError(
            f"bundled Mach-O requires macOS {version_text(minos)}, above "
            f"LSMinimumSystemVersion {MINIMUM_SYSTEM_VERSION}"
        )


def scan_bundle_for_host_paths(staging: Path, lock: Path, webframe: Path) -> dict[str, str]:
    """Fail on any staging, checkout or home path outside the runtime tree.

    stage_runtime already scanned Contents/Resources/runtime with the same
    needles. Two inputs this build may not change are exempt, by exact file and
    for the home path only: the byte-identical lock's ``#`` comment lines (uv
    pip compile records its host python) and the third-party Webframe binary
    (Go module-cache paths). Each exemption is returned for the manifest.
    """
    homes = home_directories()
    needles = sorted({str(staging), os.path.realpath(staging), str(ROOT), *homes})
    runtime = staging / "Contents" / "Resources" / "runtime"
    exemptions: dict[str, str] = {}
    for path in sorted(staging.rglob("*")):
        if path.is_symlink() or not path.is_file() or runtime in path.parents:
            continue
        data = path.read_bytes()
        hits = [needle for needle in needles if needle.encode() in data]
        if not hits:
            continue
        relative = path.relative_to(staging).as_posix()
        home_only = all(hit in homes for hit in hits)
        comment_only = all(
            line.lstrip().startswith(b"#")
            for line in data.splitlines()
            if any(home.encode() in line for home in homes)
        )
        if home_only and path == lock and comment_only:
            exemptions[relative] = "home path in '#' comment lines of the byte-identical lock"
        elif home_only and path == webframe:
            exemptions[relative] = "home path in the third-party Webframe binary"
        else:
            raise BuildError(f"bundle file embeds a build, checkout or home path: {relative}")
    return exemptions


def build(
    destination: Path = DEFAULT_DESTINATION,
    environment: Mapping[str, str] | None = None,
    *,
    system: str | None = None,
    architecture: str | None = None,
    python_build: Path | None = None,
    uv: Path | None = None,
    uv_cache: Path | None = None,
    bundle_id: str = RELEASE_BUNDLE_ID,
    sign_identity: str | None = AD_HOC_IDENTITY,
    entitlements_dir: Path | None = None,
    hardened_runtime: bool = True,
) -> Path:
    """Assemble, scan, sign nested code, record digests, seal, verify, then publish.

    *sign_identity* None skips signing entirely (debugging only); the default
    signs ad-hoc with the hardened runtime and the release entitlements.
    """
    destination = output_path(destination)
    environment = os.environ if environment is None else environment
    inputs = preflight(
        destination,
        environment,
        system=system,
        architecture=architecture,
        python_build=python_build,
        uv=uv,
        bundle_id=bundle_id,
        sign_identity=sign_identity,
        entitlements_dir=entitlements_dir,
    )
    webframe = inputs["webframe"]
    assert isinstance(webframe, Path)
    entitlements = cast(Path, inputs["entitlements_dir"])
    signing_options = {"bundle_id": bundle_id, "hardened_runtime": hardened_runtime}

    destination.parent.mkdir(parents=True, exist_ok=True)
    # Stage under the symlink-free parent so recorded paths have one spelling.
    canonical = Path(os.path.realpath(destination.parent)) / destination.name
    staging = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.build-", dir=canonical.parent)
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
        packaged_icon = staging / "Contents" / "Resources" / "AppIcon.icns"
        shutil.copyfile(cast(Path, inputs["icon"]), packaged_icon)

        staging_runtime = staging / "Contents" / "Resources" / "runtime"
        runtime, runtime_manifest = stage_runtime(
            staging_runtime,
            cast(Path, inputs["python_build"]),
            cast(Path, inputs["uv"]),
            resources / LOCK_NAME,
            cache_dir=uv_cache,
        )
        runtime_manifest.update(
            python_version=inputs["python_version"],
            uv_version=inputs["uv_version"],
            build_host={"os": platform.platform(), "arch": platform.machine()},
        )
        packaged_runtime = resources / ".runtime" / "runtime-config.json"

        with tempfile.TemporaryDirectory(prefix="seeknal-studio-launcher-") as workdir:
            launcher = compile_launcher(executable, workdir=Path(workdir))
        executable.chmod(0o755)
        with (staging / "Contents" / "Info.plist").open("wb") as output:
            plistlib.dump(
                {
                    "CFBundleName": "Seeknal Studio",
                    "CFBundleDisplayName": "Seeknal Studio",
                    "CFBundleIdentifier": bundle_id,
                    "CFBundleExecutable": "Seeknal Studio",
                    "CFBundlePackageType": "APPL",
                    "CFBundleShortVersionString": VERSION,
                    "CFBundleVersion": VERSION,
                    "CFBundleInfoDictionaryVersion": "6.0",
                    "CFBundleDevelopmentRegion": "en",
                    "CFBundleIconFile": "AppIcon",
                    "LSApplicationCategoryType": "public.app-category.developer-tools",
                    "LSMinimumSystemVersion": MINIMUM_SYSTEM_VERSION,
                    "NSHighResolutionCapable": True,
                    # Projects the user picks can live in any of these places;
                    # macOS asks on behalf of the app that started the server.
                    "NSDocumentsFolderUsageDescription":
                        "Seeknal Studio opens and saves the projects you choose in Documents.",
                    "NSDesktopFolderUsageDescription":
                        "Seeknal Studio opens and saves the projects you choose on the Desktop.",
                    "NSDownloadsFolderUsageDescription":
                        "Seeknal Studio opens and saves the projects you choose in Downloads.",
                    "NSNetworkVolumesUsageDescription":
                        "Seeknal Studio opens and saves the projects you choose on network volumes.",
                    "NSRemovableVolumesUsageDescription":
                        "Seeknal Studio opens and saves the projects you choose on removable volumes.",
                    # SSH workspaces connect to hosts on the local network.
                    "NSLocalNetworkUsageDescription":
                        "Seeknal Studio connects over SSH to the remote workspaces you add.",
                },
                output,
            )

        # Every Mach-O, including the launcher and Webframe, honours the
        # declared minimum, not only the runtime tree.
        bundle_minos, bundle_macho_count = max_macho_minos(staging)
        check_minimum_system(bundle_minos)
        host_path_exemptions = scan_bundle_for_host_paths(
            staging, resources / LOCK_NAME, packaged_webframe
        )

        try:
            signed = (
                []
                if sign_identity is None
                else macos_signing.sign_bundle(
                    staging, sign_identity, entitlements, **signing_options, seal=False
                )
            )
        except SigningError as error:
            raise BuildError(str(error)) from error
        # Every signed library must load in the signed interpreter under the
        # hardened runtime. Sealing changes none of them, so this runs here and
        # its load-order retries go into the manifest the seal then covers.
        loaded: dict[str, object] = {}
        if sign_identity is not None:
            try:
                loaded = macos_signing.check_libraries_load(
                    staging, staging_runtime / "python" / "bin" / "python3.11"
                )
            except SigningError as error:
                raise BuildError(str(error)) from error
        # Signing rewrote every nested Mach-O; digests describe the shipped bytes.
        # Taken after the library check, which runs the staged interpreter, so
        # they also cover anything that run could have left in the runtime.
        runtime_manifest.update(runtime_digests(staging_runtime))
        kind = macos_signing.identity_kind(sign_identity)
        manifest = {
            "schema_version": 2,
            "studio_version": VERSION,
            "bundle_id": bundle_id,
            "git": source_git_state(),
            "distribution": DISTRIBUTIONS[kind],
            "platform": f"macOS {MINIMUM_SYSTEM_VERSION}+",
            "verified_on": f"macOS {platform.mac_ver()[0]}",
            "architecture": inputs["architecture"],
            "seeknal_version": runtime.dist_version,
            "runtime_provenance": runtime.provenance,
            "sources": source_hashes,
            "demo_sources": demo_hashes,
            "runtime_config_sha256": sha256(packaged_runtime),
            "webframe_input_sha256": sha256(webframe),
            "webframe_packaged_sha256": sha256(packaged_webframe),
            "icon_sha256": sha256(packaged_icon),
            "launcher": launcher,
            "bundle_max_macho_minos": version_text(bundle_minos),
            "bundle_macho_file_count": bundle_macho_count,
            "signing": {
                "identity": kind,
                "hardened_runtime": sign_identity is not None and hardened_runtime,
                "timestamp": kind == "developer-id",
                "signed_files": len(signed),
                "entitlements": (
                    {} if sign_identity is None else macos_signing.entitlement_digests(entitlements)
                ),
                "dlopen": loaded,
            },
            "runtime": runtime_manifest,
            "host_path_exemptions": host_path_exemptions,
        }
        manifest_path = resources / "source-manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

        forbidden = [str(staging), str(ROOT), *home_directories(), "miniconda"]
        for owned in (executable, packaged_runtime, manifest_path):
            data = owned.read_bytes()
            if any(needle.encode() in data for needle in forbidden):
                raise BuildError(f"{owned.name} embeds a build, checkout or home path")

        if sign_identity is not None:
            try:
                macos_signing.seal_bundle(staging, sign_identity, entitlements, **signing_options)
                # The libraries were already loaded before the manifest was written.
                macos_signing.verify_signatures(staging, entitlements, **signing_options, python=None)
            except SigningError as error:
                raise BuildError(str(error)) from error
            # The signed interpreter must still start and prove its identity.
            try:
                resolved = resolve_runtime(config_path=packaged_runtime, environ={})
            except RuntimeResolutionError as error:
                raise BuildError(f"signed runtime failed verification: {error}") from error
            if resolved.runtime_root != Path(os.path.realpath(staging_runtime)):
                raise BuildError(f"signed runtime resolved to another root: {resolved.runtime_root}")
        linked = [path for path in staging.rglob("*") if path.is_symlink()]
        if linked:
            raise BuildError(f"bundle must not contain symlinks: {linked[0].relative_to(staging)}")
        os.replace(staging, canonical)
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
    parser.add_argument(
        "--python-build",
        type=Path,
        help=f"standalone CPython {PYTHON_VERSION} tree (default: uv's managed {PYTHON_BUILD_NAME})",
    )
    parser.add_argument("--uv", type=Path, help="uv executable to bundle (default: the discovered uv)")
    parser.add_argument(
        "--uv-cache",
        type=Path,
        help="uv cache directory outside the bundle (default: a temporary directory)",
    )
    parser.add_argument(
        "--bundle-id",
        default=RELEASE_BUNDLE_ID,
        help=f"CFBundleIdentifier (default: the release id {RELEASE_BUNDLE_ID})",
    )
    parser.add_argument(
        "--sign-identity",
        default=AD_HOC_IDENTITY,
        help="codesign identity: '-' signs ad-hoc (default), a real identity is refused "
        "with a placeholder-like --bundle-id, 'none' skips signing (debugging only)",
    )
    parser.add_argument(
        "--entitlements-dir",
        type=Path,
        help=f"per-role entitlements plists (default: {ENTITLEMENTS_DIR})",
    )
    parser.add_argument(
        "--no-hardened-runtime",
        action="store_true",
        help="sign without the hardened runtime (debugging only; recorded in the manifest)",
    )
    args = parser.parse_args(argv)
    if args.sign_identity == "none":
        args.sign_identity = None
    try:
        check_release_identity(args.bundle_id, args.sign_identity)
    except BuildError as error:
        parser.error(str(error))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        destination = build(
            output_path(args.output),
            python_build=args.python_build,
            uv=args.uv,
            uv_cache=output_path(args.uv_cache) if args.uv_cache else None,
            bundle_id=args.bundle_id,
            sign_identity=args.sign_identity,
            entitlements_dir=args.entitlements_dir,
            hardened_runtime=not args.no_hardened_runtime,
        )
    except BuildError as error:
        raise SystemExit(str(error)) from error
    kind = macos_signing.identity_kind(args.sign_identity)
    print(
        f"Built {destination}\n"
        f"Seeknal Studio v1 is {DISTRIBUTIONS[kind]} (signing: {kind}, not notarized) and "
        f"carries its own relocatable Seeknal {SUPPORTED_SEEKNAL_VERSION} runtime."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
