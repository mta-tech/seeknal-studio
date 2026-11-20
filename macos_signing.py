"""Sign and verify the Seeknal Studio application bundle (builder only).

Every Mach-O file is signed individually, inside out: libraries, then helper
executables, then the bundle itself, whose signature covers the main
executable and writes Contents/_CodeSignature/CodeResources over everything
else. ``--deep`` is never used to sign, so each file gets the identifier,
hardened runtime flag and entitlements chosen for its role here.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import struct
import subprocess
from typing import Sequence


# The release CFBundleIdentifier, the builder's default. Builds are signed
# ad-hoc with it until a Developer ID exists. Changing it after release resets
# the privacy (TCC) grants and LaunchServices state keyed to it, and the codesign
# designated requirement changes. Studio's own data under Application
# Support/Seeknal Studio is keyed by name and is unaffected.
RELEASE_BUNDLE_ID = "tech.mta.seeknal.studio"
# The former placeholder. It may only be signed ad-hoc; check_release_identity
# refuses any real signing identity while it, or anything that looks like it,
# is the bundle id.
PLACEHOLDER_BUNDLE_ID = "dev.seeknal.studio.unsigned"
AD_HOC_IDENTITY = "-"
# Matched against whole components of the bundle id (split at "." and "-"),
# so "dev.seeknal.studio-local" is refused but "com.localytics.studio" is not.
PLACEHOLDER_MARKERS = ("unsigned", "local", "placeholder")
# codesign identity names by certificate type; only Developer ID signatures are
# for distribution and get a secure timestamp. A SHA-1 hash or any other name
# is a real identity of unknown type.
IDENTITY_PREFIXES = (
    ("Developer ID Application:", "developer-id"),
    ("Apple Development:", "apple-development"),
    ("Mac Developer:", "apple-development"),
    ("Apple Distribution:", "apple-distribution"),
    ("3rd Party Mac Developer Application:", "apple-distribution"),
)
BUNDLE_ID_PATTERN = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+\Z")
CODESIGN = "/usr/bin/codesign"
TOOL_PATH = "/usr/bin:/bin"

MH_EXECUTE = 2
MH_DYLIB = 6
MH_BUNDLE = 8
SIGNABLE_FILETYPES = (MH_EXECUTE, MH_DYLIB, MH_BUNDLE)
# copy_python_tree turns python and python3 into copies of python3.11.
PYTHON_NAMES = ("python", "python3", "python3.11")
PYTHON_BIN = "Contents/Resources/runtime/python/bin"
UV = "Contents/Resources/runtime/tools/uv"
WEBFRAME = "Contents/Resources/studio/bin/webframe"
# Roles with their own identifier suffix and entitlements file; a library or
# any other executable is signed with neither.
ENTITLEMENT_FILES = {
    "main": "launcher.plist",
    "python": "python.plist",
    "uv": "uv.plist",
    "webframe": "webframe.plist",
}
# Python nodes load wheels from the user's uv cache that this build never
# signed, so the bundled interpreter alone opts out of library validation. It
# alone may also map MAP_JIT memory, which JIT compilers in those wheels need:
# without allow-jit the hardened runtime fails mmap(MAP_JIT) with EINVAL.
# ctypes and cffi callbacks need neither (libffi uses prebuilt trampolines).
PYTHON_ENTITLEMENT = "com.apple.security.cs.disable-library-validation"
JIT_ENTITLEMENT = "com.apple.security.cs.allow-jit"
PYTHON_ENTITLEMENTS = (PYTHON_ENTITLEMENT, JIT_ENTITLEMENT)
FORBIDDEN_ENTITLEMENTS = ("com.apple.security.get-task-allow",)


class SigningError(RuntimeError):
    """The bundle cannot be signed or its signatures do not verify."""


@dataclass(frozen=True)
class SignTarget:
    path: Path
    role: str


def identity_kind(identity: str | None) -> str:
    """none, ad-hoc, developer-id, apple-development, apple-distribution or other."""
    if identity is None:
        return "none"
    if identity == AD_HOC_IDENTITY:
        return "ad-hoc"
    for prefix, kind in IDENTITY_PREFIXES:
        if identity.startswith(prefix):
            return kind
    return "other"


def check_release_identity(bundle_id: str, sign_identity: str | None) -> None:
    """Refuse a real signing identity while the bundle id is a placeholder."""
    if not BUNDLE_ID_PATTERN.match(bundle_id):
        raise SigningError(f"bundle id is not a reverse-DNS identifier: {bundle_id!r}")
    if identity_kind(sign_identity) in ("none", "ad-hoc"):
        return
    lowered = bundle_id.lower()
    components = set(re.split(r"[.-]", lowered))
    if lowered == PLACEHOLDER_BUNDLE_ID or components & set(PLACEHOLDER_MARKERS):
        raise SigningError(
            f"refusing to sign with placeholder bundle id {bundle_id!r}; "
            "pass the release --bundle-id or sign ad-hoc with --sign-identity -"
        )


def macho_filetype(path: Path) -> int | None:
    """Return a Mach-O file's filetype, or None for any other file.

    A universal binary's slices must agree. Archives (.a) and Java class files
    are not Mach-O and return None.
    """
    with path.open("rb") as source:
        head = source.read(8)
        if head[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
            source.seek(12)
            value = source.read(4)
            return struct.unpack("<I", value)[0] if len(value) == 4 else None
        if len(head) < 8 or head[:4] not in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            return None
        count = struct.unpack(">I", head[4:8])[0]
        if not 0 < count < 20:  # Java class files share the fat magic
            return None
        wide = head[:4] == b"\xca\xfe\xba\xbf"
        entries = [source.read(32 if wide else 20) for _ in range(count)]
        types = set()
        for entry in entries:
            if len(entry) < (32 if wide else 20):
                return None
            offset = struct.unpack_from(">Q" if wide else ">I", entry, 8)[0]
            source.seek(offset)
            slice_head = source.read(16)
            if len(slice_head) < 16 or slice_head[:4] not in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
                return None
            types.add(struct.unpack_from("<I", slice_head, 12)[0])
    if len(types) != 1:
        raise SigningError(f"universal binary slices have different file types: {path}")
    return types.pop()


def main_executable(app: Path) -> Path:
    with (app / "Contents" / "Info.plist").open("rb") as source:
        name = plistlib.load(source)["CFBundleExecutable"]
    return app / "Contents" / "MacOS" / name


def signable_files(app: Path) -> list[SignTarget]:
    """Every signable Mach-O in *app*, ordered libraries, helpers, then the bundle.

    MH_OBJECT files (python.o) and static archives cannot carry a signature
    and are left to the bundle's resource seal.
    """
    main = main_executable(app)
    libraries: list[SignTarget] = []
    helpers: list[SignTarget] = []
    for path in sorted(app.rglob("*")):
        if path.is_symlink() or not path.is_file() or path == main:
            continue
        filetype = macho_filetype(path)
        if filetype not in SIGNABLE_FILETYPES:
            continue
        if filetype != MH_EXECUTE:
            libraries.append(SignTarget(path, "library"))
            continue
        relative = path.relative_to(app).as_posix()
        if path.parent.relative_to(app).as_posix() == PYTHON_BIN and path.name in PYTHON_NAMES:
            role = "python"
        elif relative == UV:
            role = "uv"
        elif relative == WEBFRAME:
            role = "webframe"
        else:
            role = "executable"
        helpers.append(SignTarget(path, role))
    if not main.is_file() or macho_filetype(main) != MH_EXECUTE:
        raise SigningError(f"main executable is not a Mach-O executable: {main}")
    return [*libraries, *helpers, SignTarget(app, "main")]


def target_identifier(target: SignTarget, bundle_id: str) -> str | None:
    """The explicit --identifier for a helper; Webframe's own is ``a.out``."""
    if target.role in ("python", "uv", "webframe"):
        return f"{bundle_id}.{target.role}"
    return None


def codesign_command(
    target: SignTarget,
    identity: str,
    entitlements_dir: Path,
    *,
    bundle_id: str,
    hardened_runtime: bool = True,
    timestamp: bool | None = None,
) -> list[str]:
    timestamp = identity_kind(identity) == "developer-id" if timestamp is None else timestamp
    argv = [CODESIGN, "--force", "--sign", identity]
    if hardened_runtime:
        argv += ["--options", "runtime"]
    argv.append("--timestamp" if timestamp else "--timestamp=none")
    identifier = target_identifier(target, bundle_id)
    if identifier is not None:
        argv += ["--identifier", identifier]
    if target.role in ENTITLEMENT_FILES:
        argv += ["--entitlements", str(entitlements_dir / ENTITLEMENT_FILES[target.role])]
    return [*argv, str(target.path)]


def run_tool(argv: Sequence[str], *, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    environment = {"PATH": TOOL_PATH}
    if os.environ.get("HOME"):
        environment["HOME"] = os.environ["HOME"]  # the keychain of a Developer ID identity
    try:
        return subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout, env=environment
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SigningError(f"{Path(argv[0]).name} failed: {error}") from error


def _sign(argv: list[str]) -> None:
    completed = run_tool(argv)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()[-1000:]
        raise SigningError(f"codesign failed for {argv[-1]}: {detail}")


def load_entitlements(entitlements_dir: Path) -> dict[str, dict]:
    """Read every role's entitlements file and enforce the release policy."""
    loaded = {}
    for role, name in ENTITLEMENT_FILES.items():
        path = entitlements_dir / name
        try:
            with path.open("rb") as source:
                value = plistlib.load(source)
        except (OSError, plistlib.InvalidFileException) as error:
            raise SigningError(f"entitlements file is missing or invalid: {path}") from error
        if not isinstance(value, dict):
            raise SigningError(f"entitlements file is not a dictionary: {path}")
        forbidden = [key for key in FORBIDDEN_ENTITLEMENTS if key in value]
        if forbidden:
            raise SigningError(f"{name} must not grant {forbidden[0]}")
        loaded[role] = value
    for entitlement in PYTHON_ENTITLEMENTS:
        if loaded["python"].get(entitlement) is not True:
            raise SigningError(f"python.plist must grant {entitlement}")
        granted = [role for role, value in loaded.items() if role != "python" and entitlement in value]
        if granted:
            raise SigningError(f"{ENTITLEMENT_FILES[granted[0]]} must not grant {entitlement}")
    return loaded


def sign_bundle(
    app: Path,
    identity: str,
    entitlements_dir: Path,
    *,
    bundle_id: str,
    hardened_runtime: bool = True,
    timestamp: bool | None = None,
    jobs: int = 8,
    seal: bool = True,
) -> list[SignTarget]:
    """Sign every nested Mach-O in *app*, then (unless *seal* is false) the bundle.

    With seal=False the caller may still write resources (the manifest) and
    must call seal_bundle afterwards; nothing signed here changes again.
    """
    check_release_identity(bundle_id, identity)
    load_entitlements(entitlements_dir)
    targets = signable_files(app)
    options = {"bundle_id": bundle_id, "hardened_runtime": hardened_runtime, "timestamp": timestamp}
    libraries = [target for target in targets if target.role == "library"]
    helpers = [target for target in targets if target.role not in ("library", "main")]
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        # list() re-raises the first failure.
        list(pool.map(
            lambda target: _sign(codesign_command(target, identity, entitlements_dir, **options)),
            libraries,
        ))
    for target in helpers:
        _sign(codesign_command(target, identity, entitlements_dir, **options))
    if seal:
        seal_bundle(
            app, identity, entitlements_dir,
            bundle_id=bundle_id, hardened_runtime=hardened_runtime, timestamp=timestamp,
        )
    return targets


def seal_bundle(
    app: Path,
    identity: str,
    entitlements_dir: Path,
    *,
    bundle_id: str,
    hardened_runtime: bool = True,
    timestamp: bool | None = None,
) -> None:
    """Sign the main executable and write the bundle's resource seal."""
    check_release_identity(bundle_id, identity)
    _sign(codesign_command(
        SignTarget(app, "main"), identity, entitlements_dir,
        bundle_id=bundle_id, hardened_runtime=hardened_runtime, timestamp=timestamp,
    ))
    if not (app / "Contents" / "_CodeSignature" / "CodeResources").is_file():
        raise SigningError(f"codesign wrote no resource seal for {app}")


# Runs in the signed interpreter under the hardened runtime, so a bundled
# library that the hardened runtime refuses to map, or that cannot load at all,
# fails the build rather than a user's job. It proves that loading succeeds,
# not that signatures are valid: python is signed with disable-library-
# validation, so codesign --verify --strict --deep checks the signatures.
DLOPEN_SWEEP = """
import ctypes, json, sys
failures = []
for path in sys.stdin.read().splitlines():
    try:
        ctypes.CDLL(path, mode=ctypes.RTLD_LOCAL)
    except OSError as error:
        failures.append([path, str(error)])
print(json.dumps(failures))
"""


def signature_details(path: Path) -> dict[str, object]:
    completed = run_tool([CODESIGN, "-d", "-vv", str(path)])
    if completed.returncode != 0:
        raise SigningError(f"{path} is not signed: {completed.stderr.strip()[-500:]}")
    text = completed.stderr + completed.stdout
    identifier = re.search(r"^Identifier=(.*)$", text, re.MULTILINE)
    flags = re.search(r"flags=0x[0-9a-f]+\(([^)]*)\)", text)
    entitlements = run_tool([CODESIGN, "-d", "--entitlements", "-", "--xml", str(path)])
    if entitlements.returncode != 0:
        raise SigningError(f"cannot read the entitlements of {path}: {entitlements.stderr.strip()}")
    payload = entitlements.stdout.strip()
    return {
        "identifier": identifier.group(1) if identifier else None,
        "flags": flags.group(1).split(",") if flags else [],
        "entitlements": plistlib.loads(payload.encode()) if payload else {},
    }


def verify_signatures(
    app: Path,
    entitlements_dir: Path,
    *,
    bundle_id: str,
    hardened_runtime: bool = True,
    python: Path | None = None,
    dlopen_timeout: int = 900,
) -> dict[str, object]:
    """Verify the sealed bundle, every helper's flags and entitlements, and dlopen.

    *python* (the signed bundled interpreter) loads every signed library; pass
    None only where the bundle carries no runnable interpreter.
    """
    completed = run_tool([CODESIGN, "--verify", "--strict", "--deep", "-vv", str(app)])
    if completed.returncode != 0:
        raise SigningError(f"codesign --verify failed for {app}: {completed.stderr.strip()[-1500:]}")
    expected = load_entitlements(entitlements_dir)
    targets = signable_files(app)
    helpers: dict[str, dict[str, object]] = {}
    for target in targets:
        if target.role == "library":
            continue
        path = main_executable(app) if target.role == "main" else target.path
        details = signature_details(path)
        relative = path.relative_to(app).as_posix()
        if hardened_runtime and "runtime" not in details["flags"]:
            raise SigningError(f"{relative} is not signed with the hardened runtime")
        wanted = expected.get(target.role, {})
        if details["entitlements"] != wanted:
            raise SigningError(f"{relative} has entitlements {details['entitlements']}, expected {wanted}")
        identifier = target_identifier(target, bundle_id)
        if target.role == "main":
            identifier = bundle_id
        if identifier is not None and details["identifier"] != identifier:
            raise SigningError(f"{relative} has identifier {details['identifier']}, expected {identifier}")
        helpers[relative] = details
    libraries = [target for target in targets if target.role == "library"]
    loaded = (
        check_libraries_load(app, python, timeout=dlopen_timeout, targets=targets)
        if python is not None
        else {"dlopen_checked": 0, "load_order_retried": []}
    )
    return {
        "verified": True,
        "signed_files": len(targets),
        "libraries": len(libraries),
        **loaded,
        "helpers": helpers,
    }


def check_libraries_load(
    app: Path,
    python: Path,
    *,
    timeout: int = 900,
    targets: list[SignTarget] | None = None,
) -> dict[str, object]:
    """Load every signed library of *app* in its signed *python*; raise on failure.

    Returns the count and the bundle-relative libraries that loaded only when
    retried alone (see dlopen_sweep), for the manifest.
    """
    libraries = [
        str(target.path)
        for target in (signable_files(app) if targets is None else targets)
        if target.role == "library"
    ]
    if not libraries:
        return {"dlopen_checked": 0, "load_order_retried": []}
    sweep = dlopen_sweep(python, libraries, timeout)
    failures = sweep["failures"]
    if failures:
        first = "; ".join(f"{Path(path).name}: {error}" for path, error in failures[:3])
        raise SigningError(f"{len(failures)} signed libraries failed to load: {first}")
    return {
        "dlopen_checked": len(libraries),
        "load_order_retried": [Path(path).relative_to(app).as_posix() for path in sweep["load_order_retried"]],
    }


def _dlopen_pass(python: Path, libraries: list[str], timeout: int) -> list[list[str]]:
    try:
        completed = subprocess.run(
            [str(python), "-I", "-B", "-c", DLOPEN_SWEEP],
            input="\n".join(libraries) + "\n",
            capture_output=True,
            text=True,
            timeout=timeout,
            env={"PATH": TOOL_PATH, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SigningError(f"signed python could not run the dlopen check: {error}") from error
    if completed.returncode != 0:
        raise SigningError(
            f"signed python crashed loading bundled libraries (exit {completed.returncode}): "
            f"{completed.stderr.strip()[-1500:]}"
        )
    lines = completed.stdout.strip().splitlines()
    try:
        failures = json.loads(lines[-1])
    except (IndexError, ValueError) as error:
        raise SigningError(
            f"signed python printed no dlopen result: {completed.stderr.strip()[-1500:]}"
        ) from error
    if not isinstance(failures, list):
        raise SigningError(f"signed python printed an unexpected dlopen result: {lines[-1][:200]}")
    return failures


# The one load-order failure dlopen_sweep forgives: libgcc_s opened
# RTLD_LOCAL first hides this TLS helper from libgfortran (scipy).
LOAD_ORDER_SYMBOL = "___emutls_get_address"


def dlopen_sweep(python: Path, libraries: list[str], timeout: int) -> dict[str, list]:
    """Load every library in one signed process; report those that cannot load.

    A library opened RTLD_LOCAL first can hide its weak definitions from later
    ones (scipy's libgcc_s hides LOAD_ORDER_SYMBOL from libgfortran), so a
    first-pass failure naming that symbol counts only if the library also
    fails alone in a fresh process; it is listed under "load_order_retried"
    when it loads alone. Every other failure, signature rejections included,
    counts at once.
    """
    failures: list[list[str]] = []
    retried: list[str] = []
    for path, error in _dlopen_pass(python, libraries, timeout):
        if LOAD_ORDER_SYMBOL not in error:
            failures.append([path, error])
            continue
        alone = _dlopen_pass(python, [path], timeout)
        if alone:
            failures.extend(alone)
        else:
            retried.append(path)
    return {"failures": failures, "load_order_retried": retried}


def entitlement_digests(entitlements_dir: Path) -> dict[str, str]:
    return {
        name: hashlib.sha256((entitlements_dir / name).read_bytes()).hexdigest()
        for name in sorted(ENTITLEMENT_FILES.values())
    }
