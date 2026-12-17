"""Resolve and verify the isolated Seeknal SDK runtime used by Studio."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import shutil
from pathlib import Path
import re
import subprocess
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union


ROOT = Path(__file__).resolve().parent
RUNTIME_DIR = ROOT / ".runtime"
DEFAULT_CONFIG = RUNTIME_DIR / "runtime-config.json"
# The one place that sets the version; requirements-runtime.txt, its lock and
# the help text in index.html must match it (tests/test_release_version.py).
SUPPORTED_SEEKNAL_VERSION = "2.14.0"
LOCK = ROOT / "requirements-runtime.lock.txt"
BUNDLED_SCHEMA_VERSION = 2
# The only Python variables an SDK child inherits. Every other PYTHON* name
# can select code or paths (PYTHONEXECUTABLE and __PYVENV_LAUNCHER__ move
# sys.prefix even under -I), and VIRTUAL_ENV steers uv to another environment.
PYTHON_ENV_ALLOWED = frozenset({
    "PYTHONUNBUFFERED", "PYTHONIOENCODING", "PYTHONUTF8",
    "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE",
})
_SHA256 = re.compile(r"[0-9a-f]{64}")


def selects_python_code(name: str) -> bool:
    """True for an environment variable no Studio Python child may inherit."""
    return (
        name.startswith("PYTHON") and name not in PYTHON_ENV_ALLOWED
    ) or name in ("__PYVENV_LAUNCHER__", "VIRTUAL_ENV")


def find_uv(
    environ: Optional[Mapping[str, str]] = None,
    runtime: Optional["RuntimeInfo"] = None,
) -> Optional[str]:
    """Find the bundled uv, or the existing user-installed uv without changing PATH priority."""
    if runtime is not None and runtime.kind == "bundled" and runtime.uv is not None:
        return str(runtime.uv)
    env = os.environ if environ is None else environ
    home = Path(env.get("HOME") or Path.home())
    for candidate in (env.get("UV"), str(home / ".local/bin/uv"),
                      shutil.which("uv", path=env.get("PATH", "/usr/bin:/bin")),
                      str(home / ".cargo/bin/uv")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class RuntimeResolutionError(RuntimeError):
    """Raised when Studio cannot prove a supported Seeknal runtime identity."""


@dataclass(frozen=True)
class RuntimeIdentity:
    python: Path
    seeknal: Path
    sdk_root: Path
    module_file: Path
    version: str
    dist_version: str
    prefix: Path
    distributions_sha256: str = ""
    distribution_count: int = 0


@dataclass(frozen=True)
class RuntimeInfo:
    python: Path
    seeknal: Path
    sdk_root: Path
    module_file: Path
    version: str
    dist_version: str
    provenance: str
    kind: str = "dev"
    runtime_root: Optional[Path] = None
    uv: Optional[Path] = None
    tools_dir: Optional[Path] = None
    lock_sha256: Optional[str] = None


_IDENTITY_SCRIPT = r"""
import hashlib
import importlib.metadata as metadata
import importlib.util
import json
from pathlib import Path
import re
import sys

dist_version = metadata.version("seeknal")
spec = importlib.util.find_spec("seeknal")
if spec is None or spec.origin is None:
    raise RuntimeError("the seeknal distribution has no importable seeknal module")
module_file = Path(spec.origin).resolve(strict=True)
prefix = Path(sys.prefix).resolve(strict=True)
try:
    module_file.relative_to(prefix)
except ValueError as exc:
    raise RuntimeError(
        f"seeknal module is outside the selected interpreter prefix: {module_file}"
    ) from exc
seeknal = prefix / "bin" / "seeknal"
if not seeknal.is_file():
    raise RuntimeError(f"seeknal CLI is missing from the selected runtime: {seeknal}")
# Same normalization as distributions_digest() in the resolver.
pins = sorted(
    re.sub(r"[-_.]+", "-", str(dist.metadata["Name"] or "")).lower() + "==" + str(dist.version)
    for dist in metadata.distributions()
)
print(json.dumps({
    "python": sys.executable,
    "seeknal": str(seeknal),
    "sdk_root": str(module_file.parent),
    "module_file": str(module_file),
    "version": dist_version,
    "dist_version": dist_version,
    "prefix": str(prefix),
    "distributions_sha256": hashlib.sha256(("\n".join(pins) + "\n").encode()).hexdigest(),
    "distribution_count": len(pins),
}))
"""


def distributions_digest(pins: Sequence[str]) -> str:
    """Digest sorted, name-normalized ``name==version`` pins like the identity script."""
    return hashlib.sha256(("\n".join(sorted(pins)) + "\n").encode()).hexdigest()


def locked_pins(lock: Path) -> List[str]:
    """Read the normalized ``name==version`` pins from a hashed uv lock file."""
    pins = []
    for line in lock.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)", line)
        if match:
            pins.append(re.sub(r"[-_.]+", "-", match.group(1)).lower() + "==" + match.group(2))
    return sorted(pins)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _absolute_path(value: Union[str, os.PathLike], *, label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise RuntimeResolutionError(f"{label} must be an absolute path: {path}")
    # Collapse ``..`` without resolving the managed venv's intentional Python
    # symlink to its base interpreter outside the venv.
    return Path(os.path.abspath(path))


def runtime_identity(python: Union[Path, str]) -> RuntimeIdentity:
    """Read identity through *python* without importing the Seeknal SDK here."""

    executable = _absolute_path(python, label="runtime python")
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise RuntimeResolutionError(f"runtime python is not executable: {executable}")
    try:
        completed = subprocess.run(
            [str(executable), "-I", "-B", "-c", _IDENTITY_SCRIPT],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
        payload = json.loads(completed.stdout)
    except (subprocess.SubprocessError, json.JSONDecodeError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise RuntimeResolutionError(
            f"cannot identify Seeknal runtime {executable}: {detail.strip()}"
        ) from exc

    try:
        return RuntimeIdentity(
            python=_absolute_path(payload["python"], label="identified python"),
            seeknal=_absolute_path(payload["seeknal"], label="identified seeknal CLI"),
            sdk_root=_absolute_path(payload["sdk_root"], label="identified SDK root"),
            module_file=_absolute_path(payload["module_file"], label="identified module"),
            version=str(payload["version"]),
            dist_version=str(payload["dist_version"]),
            prefix=_absolute_path(payload["prefix"], label="identified prefix"),
            distributions_sha256=str(payload["distributions_sha256"]),
            distribution_count=int(payload["distribution_count"]),
        )
    except (KeyError, TypeError, ValueError, RuntimeResolutionError) as exc:
        raise RuntimeResolutionError(
            f"runtime identity from {executable} is malformed"
        ) from exc


def _config_python(config_path: Path) -> Tuple[Path, str, Optional[Path]]:
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        schema_version = payload.get("schema_version", 1)
        if type(schema_version) is not int or schema_version != 1:
            raise RuntimeResolutionError(
                f"unsupported runtime config schema {payload.get('schema_version')!r}: "
                f"{config_path}"
            )
        python = _absolute_path(payload["python"], label="configured runtime python")
        runtime_root_value = payload.get("runtime_root")
        runtime_root = (
            _absolute_path(runtime_root_value, label="configured runtime root")
            if runtime_root_value is not None
            else None
        )
    except (OSError, json.JSONDecodeError, KeyError, TypeError, AttributeError) as exc:
        raise RuntimeResolutionError(f"invalid runtime config {config_path}: {exc}") from exc
    return python, str(payload.get("provenance") or f"config:{config_path}"), runtime_root


def _is_bundled_schema(payload: object) -> bool:
    # Exactly the int 2: True and 2.0 compare equal to an int but are not one.
    if not isinstance(payload, dict):
        return False
    schema_version = payload.get("schema_version")
    return type(schema_version) is int and schema_version == BUNDLED_SCHEMA_VERSION


def _peek_config(config_path: Path) -> Optional[Dict[str, Any]]:
    """Read a config only to select its mode; dev errors surface where they did."""
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _in_app_bundle(studio: Path) -> bool:
    """True when *studio* sits at <name>.app/Contents/Resources/studio."""
    return studio.parent.name == "Resources" and studio.parent.parent.name == "Contents"


def _bundled_payload(config_path: Path) -> Dict[str, Any]:
    """Load an app bundle's config; inside a bundle nothing else is acceptable."""
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeResolutionError(
            f"bundled runtime config is missing or unreadable: {config_path}: {exc}"
        ) from exc
    if not _is_bundled_schema(payload):
        schema = payload.get("schema_version") if isinstance(payload, dict) else None
        raise RuntimeResolutionError(
            f"bundled runtime config must be schema {BUNDLED_SCHEMA_VERSION}, "
            f"got {schema!r}: {config_path}"
        )
    return payload


def _relative_path(value: object, *, label: str, allow_parent: bool = False) -> Path:
    if not isinstance(value, str) or not value:
        raise RuntimeResolutionError(f"bundled runtime {label} must be a relative path")
    if "\0" in value:
        # os.path.realpath would raise ValueError, not a resolution error.
        raise RuntimeResolutionError(f"bundled runtime {label} must not contain a NUL byte: {value!r}")
    path = Path(value)
    if path.is_absolute():
        raise RuntimeResolutionError(f"bundled runtime {label} must be relative: {value}")
    parts = path.parts
    if allow_parent:
        # Only the leading climb out of the config directory is allowed.
        while parts and parts[0] == "..":
            parts = parts[1:]
    if not parts or any(part in ("..", ".") for part in parts):
        raise RuntimeResolutionError(f"bundled runtime {label} must not contain '..': {value}")
    return path


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return path != root


def _no_symlinks(root: Path, path: Path, *, label: str) -> None:
    current = root
    for part in ("", *path.relative_to(root).parts):
        current = current / part if part else current
        if current.is_symlink():
            raise RuntimeResolutionError(f"bundled runtime {label} contains a symlink: {current}")


def _bundled_tool(path: Path, tools_dir: Path, *, label: str) -> Path:
    if path.parent != tools_dir:
        raise RuntimeResolutionError(f"bundled {label} must live in {tools_dir}: {path}")
    if path.is_symlink():
        raise RuntimeResolutionError(f"bundled {label} must not be a symlink: {path}")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeResolutionError(f"bundled {label} is missing or not executable: {path}")
    return path


def _resolve_bundled(
    config: Path, payload: Mapping[str, Any], env: Mapping[str, str]
) -> RuntimeInfo:
    """Resolve the app-bundled runtime and fail closed on any identity drift.

    SEEKNAL_SIGNAL and SEEKNAL_STUDIO_RUNTIME_CONFIG are ignored here; the only
    accepted SEEKNAL_RUNTIME_PYTHON is the bundled interpreter launch.py hands
    to its service.
    """

    # The default config anchors at this Studio copy; an explicit config (the
    # builder verifying its staging tree) anchors at its own studio directory.
    studio = ROOT if config == DEFAULT_CONFIG else config.parent.parent
    lock = LOCK if config == DEFAULT_CONFIG else studio / LOCK.name
    resources = studio.parent
    if (
        config != studio / ".runtime" / "runtime-config.json"
        or studio.name != "studio"
        or not _in_app_bundle(studio)
    ):
        raise RuntimeResolutionError(
            f"bundled runtime config must live in Contents/Resources/studio/.runtime: {config}"
        )
    if payload.get("kind") != "bundled":
        raise RuntimeResolutionError(f"bundled runtime config has an unknown kind: {config}")
    try:
        runtime_root = Path(os.path.normpath(
            config.parent / _relative_path(payload["runtime_root"], label="root", allow_parent=True)
        ))
        python = runtime_root / _relative_path(payload["python"], label="python")
        uv = runtime_root / _relative_path(payload["uv"], label="uv")
        shim = runtime_root / _relative_path(payload["seeknal_shim"], label="seeknal shim")
        lock_sha256 = payload["lock_sha256"]
        distributions_sha256 = payload["distributions_sha256"]
        distribution_count = payload["distribution_count"]
        expected_version = str(payload["expected_seeknal_version"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeResolutionError(f"invalid bundled runtime config {config}: {exc}") from exc
    for label, digest in (("lock_sha256", lock_sha256), ("distributions_sha256", distributions_sha256)):
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise RuntimeResolutionError(
                f"bundled runtime config {label} must be 64 lowercase hex characters: {config}"
            )
    # Exactly a positive int, like schema_version: not "152", 152.9 or True.
    if type(distribution_count) is not int or distribution_count <= 0:
        raise RuntimeResolutionError(
            f"bundled runtime config distribution_count must be a positive integer, "
            f"got {distribution_count!r}: {config}"
        )
    if not _inside(runtime_root, resources):
        raise RuntimeResolutionError(
            f"bundled runtime root escapes {resources}: {runtime_root}"
        )
    python_home = runtime_root / "python"
    if not _inside(python, python_home):
        raise RuntimeResolutionError(f"bundled runtime python escapes {python_home}: {python}")
    _no_symlinks(resources, python, label="python path")
    real_home = Path(os.path.realpath(python_home))
    if not _inside(Path(os.path.realpath(python)), real_home):
        raise RuntimeResolutionError(f"bundled runtime python resolves outside {real_home}: {python}")
    tools_dir = runtime_root / "tools"
    _bundled_tool(uv, tools_dir, label="uv")
    _bundled_tool(shim, tools_dir, label="seeknal shim")
    _no_symlinks(resources, uv, label="uv path")
    _no_symlinks(resources, shim, label="seeknal shim path")
    if expected_version != SUPPORTED_SEEKNAL_VERSION:
        raise RuntimeResolutionError(
            f"bundled runtime config expects Seeknal {expected_version}, "
            f"Studio supports {SUPPORTED_SEEKNAL_VERSION}"
        )
    override = env.get("SEEKNAL_RUNTIME_PYTHON")
    if override and _absolute_path(override, label="SEEKNAL_RUNTIME_PYTHON") != python:
        raise RuntimeResolutionError(
            f"SEEKNAL_RUNTIME_PYTHON must be the bundled runtime python {python}: {override}"
        )
    try:
        actual_lock = _sha256(lock)
    except OSError as exc:
        raise RuntimeResolutionError(f"bundled runtime lock is unreadable: {lock}") from exc
    if actual_lock != lock_sha256:
        raise RuntimeResolutionError(
            f"bundled runtime lock sha256 mismatch: expected {lock_sha256}, got {actual_lock}"
        )

    provenance = f"bundled:{lock_sha256[:16]}"
    identity = runtime_identity(python)
    if identity.dist_version != SUPPORTED_SEEKNAL_VERSION:
        raise RuntimeResolutionError(
            "unsupported Seeknal runtime: "
            f"expected {SUPPORTED_SEEKNAL_VERSION}, got {identity.dist_version} "
            f"from {identity.module_file} ({provenance})"
        )
    if identity.prefix != real_home:
        raise RuntimeResolutionError(
            f"bundled runtime prefix mismatch: expected {real_home}, got {identity.prefix}"
        )
    if os.path.realpath(identity.python) != os.path.realpath(python):
        raise RuntimeResolutionError(
            f"bundled runtime identified another python: {identity.python}"
        )
    if not _inside(identity.module_file, real_home):
        raise RuntimeResolutionError(
            f"bundled seeknal module is outside {real_home}: {identity.module_file}"
        )
    if (
        identity.distributions_sha256 != distributions_sha256
        or identity.distribution_count != distribution_count
    ):
        raise RuntimeResolutionError(
            "bundled runtime distributions do not match the build: expected "
            f"{distribution_count} distributions {distributions_sha256}, got "
            f"{identity.distribution_count} distributions {identity.distributions_sha256}"
        )
    return RuntimeInfo(
        python=identity.python,
        seeknal=identity.seeknal,
        sdk_root=identity.sdk_root,
        module_file=identity.module_file,
        version=identity.version,
        dist_version=identity.dist_version,
        provenance=provenance,
        kind="bundled",
        runtime_root=runtime_root,
        uv=uv,
        tools_dir=tools_dir,
        lock_sha256=lock_sha256,
    )


def resolve_runtime(
    config_path: Optional[Union[Path, str]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> RuntimeInfo:
    """Resolve Studio's selected runtime and require the supported SDK version.

    Overrides are intentionally explicit. Studio never falls back to the editable
    Signal checkout when its managed runtime is missing or invalid.
    """

    env = os.environ if environ is None else environ
    # An app bundle is recognised by where this module sits, never by whether
    # its config parses or by an environment variable: a bundled Studio with a
    # missing or damaged config fails closed instead of honouring dev overrides.
    if _in_app_bundle(ROOT):
        if config_path is not None and Path(os.path.abspath(config_path)) != DEFAULT_CONFIG:
            raise RuntimeResolutionError(
                f"an app-bundled Studio only accepts its own runtime config: {config_path}"
            )
        return _resolve_bundled(DEFAULT_CONFIG, _bundled_payload(DEFAULT_CONFIG), env)
    # Outside a bundle, a schema-2 config is honoured only when it is placed in
    # an app layout (the builder verifying its staging tree).
    bundled_config = Path(config_path or DEFAULT_CONFIG).expanduser()
    payload = _peek_config(bundled_config) if bundled_config.is_absolute() else None
    if payload is not None and _is_bundled_schema(payload):
        return _resolve_bundled(Path(os.path.abspath(bundled_config)), payload, env)
    if env.get("SEEKNAL_RUNTIME_PYTHON"):
        python = _absolute_path(
            env["SEEKNAL_RUNTIME_PYTHON"], label="SEEKNAL_RUNTIME_PYTHON"
        )
        provenance = "override:SEEKNAL_RUNTIME_PYTHON"
    elif env.get("SEEKNAL_SIGNAL"):
        signal_root = _absolute_path(env["SEEKNAL_SIGNAL"], label="SEEKNAL_SIGNAL")
        python = signal_root / ".venv" / "bin" / "python"
        provenance = "override:SEEKNAL_SIGNAL"
    else:
        selected_config = config_path or env.get("SEEKNAL_STUDIO_RUNTIME_CONFIG")
        config = _absolute_path(
            selected_config or DEFAULT_CONFIG,
            label="runtime config",
        )
        python, provenance, runtime_root = _config_python(config)
        if config == DEFAULT_CONFIG:
            if runtime_root is None:
                raise RuntimeResolutionError(
                    f"bundled runtime config must declare runtime_root: {config}"
                )
            managed_venv = runtime_root / "venv"
            try:
                python.relative_to(managed_venv)
            except ValueError as exc:
                raise RuntimeResolutionError(
                    f"bundled runtime python escapes {managed_venv}: {python}"
                ) from exc

    identity = runtime_identity(python)
    if identity.dist_version != SUPPORTED_SEEKNAL_VERSION:
        raise RuntimeResolutionError(
            "unsupported Seeknal runtime: "
            f"expected {SUPPORTED_SEEKNAL_VERSION}, got {identity.dist_version} "
            f"from {identity.module_file} ({provenance})"
        )
    return RuntimeInfo(
        python=identity.python,
        seeknal=identity.seeknal,
        sdk_root=identity.sdk_root,
        module_file=identity.module_file,
        version=identity.version,
        dist_version=identity.dist_version,
        provenance=provenance,
    )
