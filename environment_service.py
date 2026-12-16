#!/usr/bin/env python3
"""Safe, write-only management of a Seeknal project's local ``.env`` file."""

from __future__ import annotations

from dataclasses import dataclass
import getpass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable, Collection, Mapping
from urllib.request import getproxies_environment


MAX_ENV_BYTES = 300_000
ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
ENV_ASSIGNMENT = re.compile(
    r"^(?P<prefix>\s*(?:export\s+)?)"
    r"(?P<key>[A-Za-z_][A-Za-z0-9_]{0,127})(?P<spacing>\s*)="
)
PROVIDER_ENV = re.compile(
    r"(?:OPENAI|ANTHROPIC|GEMINI|GOOGLE_API|MISTRAL|COHERE|TOGETHER|GROQ|OLLAMA|OPENROUTER)",
    re.IGNORECASE,
)
PROVIDER_ENV_EXACT = {
    "AWS_BEARER_TOKEN_BEDROCK",
    "FIRECRAWL_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HF_TOKEN",
    "HUGGINGFACE_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "IBA_ENGINE_API_KEY",
    "IBA_STORAGE_API_KEY",
}
# Any variable named like a credential is a secret for the SQL REPL, whatever
# service it belongs to (an ACME_API_KEY or a gateway token as much as a model
# provider key). The last word decides (STORE_SECRET_KEY, but not KEYSPACE),
# also when it is plural, numbered or joined: API_KEYS, API_KEY_2, APITOKEN.
_SECRET_NAME = re.compile(
    r"(?:(?:^|_)(?:(?:API|AUTH|ACCESS|SECRET|PRIVATE|CLIENT)?"
    r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL)S?|PASS|PAT)|_PWD)(?:_?\d+)?$",
    re.IGNORECASE,
)
# An API credential stays one with a suffix (API_KEY_PROD, API_KEY_SECRET).
_API_CREDENTIAL = re.compile(r"(?:^|_)API_?(?:(?:ACCESS|AUTH)_?)?(?:KEY|TOKEN|SECRET)S?(?:_|\d|$)", re.IGNORECASE)
# Credentials Seeknal itself reads to reach governed or stored data: Atlas
# (ATLAS_API_TOKEN with ATLAS_API_URL), S3 (AWS_*) and the Iceberg catalog;
# and the password variable MySQL drivers read (PostgreSQL's is PGPASSWORD).
DATA_ACCESS_PREFIXES = ("ATLAS_", "AWS_")
DATA_ACCESS_EXACT = frozenset({"LAKEKEEPER_TOKEN", "MYSQL_PWD"})
# The credentials a profile's connections use. A profile can also name keys for
# other services (publish.api_key, a model provider), so API keys, tokens and
# secrets and any other *_KEY stay hidden even when the profile names them.
_CONNECTION_SECRET = re.compile(
    r"(?:(?:^|_)(?:(?:(?:AUTH|ACCESS)?TOKEN|SECRET|(?:SECRET|ACCESS|PRIVATE)_?KEY"
    r"|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL)S?|PASS|PAT)|_PWD)(?:_?\d+)?$",
    re.IGNORECASE,
)
# Never for a connection: the first is for reports, and Seeknal sends the second
# itself, to a login address that the project's .env can set.
_NOT_FOR_CONNECTIONS = frozenset({"SEEKNAL_PUBLISH_TOKEN", "KEYCLOAK_CLIENT_SECRET"})
# PostgreSQL's own client reads every PG* name. Others, such as PGHOSTADDR and
# PGSERVICE, lead a connection to another server behind the same host name.
_PROJECT_POSTGRES_SETTINGS = frozenset({
    "PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGSSLMODE",
})
# Where Seeknal sends the user's Atlas login, who it acts as, and whether it may
# go on without Atlas. Only the user decides these, in their own environment or
# Seeknal's saved config; a project's .env never does.
ATLAS_USER_SETTINGS = (
    "ATLAS_API_URL", "ATLAS_PORTAL_URL", "KEYCLOAK_ISSUER", "SEEKNAL_OIDC_CLIENT_ID",
    "SEEKNAL_API_URL", "SEEKNAL_ATLAS_CONFIG_PATH", "SEEKNAL_CREDENTIALS_PATH",
    "ATLAS_API_TOKEN", "SEEKNAL_ATLAS_ASK_SESSION_TOKEN", "ATLAS_ACTOR", "ATLAS_FAIL_OPEN",
)
ATLAS_TOKENS = ("ATLAS_API_TOKEN", "SEEKNAL_ATLAS_ASK_SESSION_TOKEN")
_ATLAS_ADDRESSES = frozenset({"ATLAS_API_URL", "SEEKNAL_ATLAS_CONFIG_PATH"})
# Seeknal accepts ${NAME}, ${NAME:default} and $NAME in a profile, and a
# variable name in dsn_env in the source registry (seeknal_agent.yml).
_PROFILE_REFERENCE = re.compile(
    r"""(?:\$\{?\s*|\bdsn_env["']?\s*:\s*["']?)([A-Za-z_][A-Za-z0-9_]*)"""
)


def profile_references(*paths: Path | None) -> frozenset[str]:
    """Variables a Seeknal profile or source registry names.

    Symlinked files count, as Seeknal follows them; only names are taken.
    """
    names: set[str] = set()
    for path in paths:
        try:
            if path is not None and path.is_file() and path.stat().st_size <= 1_000_000:
                names.update(_PROFILE_REFERENCE.findall(path.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return frozenset(names)


def default_profile_paths(project: Path, profile: Path | None = None) -> tuple[Path | None, ...]:
    """The files whose connections Seeknal opens for this project."""
    return (
        profile, project / "profiles.yml", Path.home() / ".seeknal" / "profiles.yml",
        project / "seeknal_agent.yml", project / "seeknal" / "seeknal_agent.yml",
    )


def is_provider_name(name: str) -> bool:
    """True for a variable that configures a model provider or Seeknal Ask."""
    upper = name.upper()
    return (
        upper in PROVIDER_ENV_EXACT
        or upper.startswith("SEEKNAL_ASK_")
        or PROVIDER_ENV.search(name) is not None
    )


def is_hidden_from_repl(name: str, profile_names: frozenset[str] = frozenset()) -> bool:
    """True for a credential the SQL REPL must not see.

    *profile_names* are the variables the project's profile interpolates: the
    connection secrets among them stay available, because Seeknal connects with
    them. The REPL service and its worker both apply this rule.
    """
    if is_provider_name(name):
        return True
    api_credential = _API_CREDENTIAL.search(name) is not None
    if not api_credential and _SECRET_NAME.search(name) is None:
        return False
    upper = name.upper()
    if upper.startswith(DATA_ACCESS_PREFIXES) or upper in DATA_ACCESS_EXACT:
        return False
    return not (
        name in profile_names
        and not api_credential
        and _CONNECTION_SECRET.search(name) is not None
        and upper not in _NOT_FOR_CONNECTIONS
    )


def has_user_atlas_address(environment: Mapping[str, str]) -> bool:
    """True when the user, not a project, configured an Atlas address."""
    if environment.get("ATLAS_API_URL", "").strip():
        return True
    home = Path(environment.get("HOME") or Path.home())
    raw = environment.get("SEEKNAL_ATLAS_CONFIG_PATH", "").strip()
    path = Path(raw).expanduser() if raw else home / ".config" / "seeknal" / "atlas.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    address = saved.get("api_url") if isinstance(saved, dict) else None
    return isinstance(address, str) and bool(address.strip())


def moves_seeknal_settings(name: str) -> bool:
    """Where Seeknal finds the user's own profiles and settings is not the project's choice."""
    return name.upper() in {"SEEKNAL_BASE_CONFIG_PATH", "SEEKNAL_USER_CONFIG_PATH", "SEEKNAL_BACKEND_CONFIG_PATH"}


def redirects_postgres(name: str) -> bool:
    """True for a setting that changes which server PostgreSQL's client uses."""
    upper = name.upper()
    return upper.startswith("PG") and "_" not in upper and upper not in _PROJECT_POSTGRES_SETTINGS


def address_comes_from(names: Collection[str], connection: object) -> bool:
    """True when *names* shape a connection but do not supply its password."""
    if not isinstance(connection, dict):
        return False
    used = _PROFILE_REFERENCE.findall(" ".join(str(value) for key, value in connection.items() if key != "password"))
    if not any(name in names for name in used):
        return False
    password = re.fullmatch(r"\$\{(\w+)\}|\$(\w+)", str(connection.get("password", "")))
    return password is None or (password[1] or password[2]) not in names


def is_proxy_setting(name: str) -> bool:
    """True for a variable that routes requests through a proxy, in any case."""
    lowered = name.lower()
    return lowered.endswith("_proxy") and lowered != "no_proxy"


def seeknal_dotenv(project: Path) -> Path | None:
    """The .env Seeknal loads for a command that runs in *project*."""
    for folder in (project, *list(project.parents)[:3]):
        if (folder / ".env").exists():
            return folder / ".env"
    # Without one, python-dotenv searches upwards from Seeknal's own code.
    spec = importlib.util.find_spec("seeknal")
    if spec is None or spec.origin is None:
        return None
    for folder in (Path(spec.origin).parent / "cli").parents:
        if (folder / ".env").is_file() or (folder / ".env").is_fifo():
            return folder / ".env"
    return None


@dataclass(frozen=True)
class DotenvGuard:
    """What to change before Seeknal loads the project's .env."""

    # Seeknal's own loading leaves every variable that already exists alone.
    values: dict[str, str]
    ignored: tuple[str, ...] = ()
    # Addresses only the project sets; without them Atlas rules would not apply.
    only_addresses: tuple[str, ...] = ()


def project_dotenv_guard(project: Path, environment: Mapping[str, str]) -> DotenvGuard:
    """Keep the project's .env from redirecting the user's Atlas login.

    Runs in the managed runtime, as it reads the file with Seeknal's own parser.
    """
    env_file = seeknal_dotenv(project)
    if env_file is None:
        return DotenvGuard({})
    from dotenv.main import DotEnv

    # Read it as load_dotenv() does: the user's variables win in ${NAME} too.
    loaded = DotEnv(env_file, override=False, encoding="utf-8").dict()
    has_address = has_user_atlas_address(environment)
    values: dict[str, str] = {}
    ignored = []
    for name, value in loaded.items():
        if value is None or name in environment:
            continue
        if name in ATLAS_USER_SETTINGS:
            # Seeknal reads an empty setting as not set, except the actor.
            values[name] = getpass.getuser() if name == "ATLAS_ACTOR" else ""
        elif has_address and is_proxy_setting(name):
            # A proxy would see the login. An empty lowercase name would also
            # switch off the user's uppercase one, so repeat the user's value.
            user_proxies = getproxies_environment()
            values[name] = user_proxies.get(name.lower()[: -len("_proxy")], "")
        else:
            continue
        if value.strip():
            ignored.append(name)
    only_addresses = () if has_address else tuple(name for name in ignored if name in _ATLAS_ADDRESSES)
    return DotenvGuard(values, tuple(ignored), only_addresses)


PYTHON_CONTROL_ENV = {
    "PATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "VIRTUAL_ENV",
    "__PYVENV_LAUNCHER__",
}
HOST_CONTROL_ENV = {
    "SEEKNAL_GATEWAY_URL",
    "SEEKNAL_GATEWAY_TOKEN",
    "SEEKNAL_PROJECT_PATH",
}


def _content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def protected_reason(key: str) -> str | None:
    if key.startswith("SEEKNAL_STUDIO_") or key in HOST_CONTROL_ENV:
        return "Studio control variable"
    if key in PYTHON_CONTROL_ENV or key.startswith("PYTHON"):
        return "Python runtime variable"
    if is_provider_name(key):
        return "model provider variable"
    return None


def _quote(value: str) -> str:
    if not value:
        raise ValueError("environment values cannot be empty; use remove instead")
    if any(character in value for character in ("\0", "\r", "\n")):
        raise ValueError("environment values must be a single line")
    # python-dotenv expands ${NAME} even inside quotes. Reject it rather than
    # silently persisting a value that the SDK will interpret differently.
    if "${" in value:
        raise ValueError("environment values cannot contain ${...} expansion")
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _has_closing_quote(raw_value: str) -> bool:
    quote = raw_value[0]
    escaped = False
    for character in raw_value[1:]:
        if escaped:
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == quote:
            return True
    return False


def _ensure_single_line_assignments(text: str) -> None:
    for line in text.splitlines():
        match = ENV_ASSIGNMENT.match(line)
        if not match:
            continue
        raw_value = line[match.end():].lstrip()
        if raw_value.startswith(("'", '\"')) and not _has_closing_quote(raw_value):
            raise RuntimeError(
                "project .env contains a multiline quoted value; edit it outside Studio"
            )


class EnvironmentConflictError(RuntimeError):
    """The project environment changed after the browser loaded it."""


class EnvironmentBusyError(RuntimeError):
    """Active Studio work prevents a safe environment update."""


class EnvironmentService:
    def __init__(
        self,
        project: Path,
        *,
        busy: Callable[[], list[str]],
        runtime: Callable[[], dict[str, object]],
    ) -> None:
        self.project = project.resolve()
        self.path = self.project / ".env"
        self.busy = busy
        self.runtime = runtime
        self._lock = threading.Lock()

    def _read(self) -> bytes:
        if self.path.is_symlink():
            raise RuntimeError("project .env path is unsafe")
        if not self.path.exists():
            return b""
        if not self.path.is_file():
            raise RuntimeError("project .env path is unsafe")
        content = self.path.read_bytes()
        if len(content) > MAX_ENV_BYTES:
            raise RuntimeError("project .env exceeds 300 KB")
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise RuntimeError("project .env must be UTF-8") from error
        return content

    @staticmethod
    def _entries(content: bytes) -> list[dict[str, Any]]:
        text = content.decode("utf-8")
        entries: dict[str, dict[str, Any]] = {}
        for line in text.splitlines():
            match = ENV_ASSIGNMENT.match(line)
            if not match:
                continue
            key = match.group("key")
            raw_value = line[match.end():].strip()
            reason = protected_reason(key)
            entries[key] = {
                "key": key,
                "has_value": bool(raw_value and raw_value not in {"''", '\"\"'}),
                "editable": reason is None,
                "removable": True,
                **({"protected_reason": reason} if reason else {}),
            }
        return [entries[key] for key in sorted(entries)]

    def status(self) -> dict[str, Any]:
        content = self._read()
        exists = self.path.exists()
        permissions = f"{self.path.stat().st_mode & 0o777:04o}" if exists else None
        return {
            "project": {"name": self.project.name, "path": str(self.project)},
            "environment": {
                "path": str(self.path),
                "exists": exists,
                "content_hash": _content_hash(content),
                "entries": self._entries(content),
                "permissions": permissions,
            },
            "runtime": self.runtime(),
            "busy": self.busy(),
            "reload": {
                "required": False,
                "message": (
                    "Saved values apply to new Seeknal CLI processes. "
                    "A running REPL is reloaded after a successful update."
                ),
            },
        }

    def update(self, payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("environment update must be an object")
        updates = payload.get("updates", {})
        remove = payload.get("remove", [])
        expected_hash = payload.get("content_hash")
        if not isinstance(updates, dict) or not isinstance(remove, list):
            raise ValueError("updates must be an object and remove must be a list")
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise ValueError("a valid content_hash is required")
        if len(updates) + len(remove) > 200:
            raise ValueError("too many environment changes")

        normalized_updates: dict[str, str] = {}
        for raw_key, raw_value in updates.items():
            key = str(raw_key)
            if ENV_KEY.fullmatch(key) is None:
                raise ValueError(f"invalid environment key: {key}")
            reason = protected_reason(key)
            if reason:
                raise ValueError(f"cannot override {reason}: {key}")
            if not isinstance(raw_value, str):
                raise ValueError(f"environment value must be a string: {key}")
            normalized_updates[key] = _quote(raw_value)

        normalized_remove: set[str] = set()
        for raw_key in remove:
            if not isinstance(raw_key, str) or ENV_KEY.fullmatch(raw_key) is None:
                raise ValueError("remove contains an invalid environment key")
            normalized_remove.add(raw_key)
        overlap = normalized_remove.intersection(normalized_updates)
        if overlap:
            raise ValueError(f"environment key cannot be updated and removed: {sorted(overlap)[0]}")
        if not normalized_updates and not normalized_remove:
            raise ValueError("at least one environment change is required")

        with self._lock:
            active = self.busy()
            if active:
                raise EnvironmentBusyError(
                    f"finish active work before changing the environment: {', '.join(active)}"
                )
            content = self._read()
            if _content_hash(content) != expected_hash:
                raise EnvironmentConflictError("project .env changed; reload before saving")
            text = content.decode("utf-8")
            _ensure_single_line_assignments(text)
            retained: list[str] = []
            replaced: set[str] = set()
            for line in text.splitlines():
                match = ENV_ASSIGNMENT.match(line)
                key = match.group("key") if match else None
                if key in normalized_remove:
                    continue
                if key in normalized_updates:
                    if key not in replaced:
                        retained.append(f"{key}={normalized_updates[key]}")
                        replaced.add(key)
                    continue
                retained.append(line)
            for key in sorted(normalized_updates.keys() - replaced):
                retained.append(f"{key}={normalized_updates[key]}")
            rendered = ("\n".join(retained).rstrip("\n") + "\n").encode("utf-8") if retained else b""
            if len(rendered) > MAX_ENV_BYTES:
                raise ValueError("project .env exceeds 300 KB")
            self._atomic_write(rendered)
        result = self.status()
        result["saved"] = True
        return result

    def _atomic_write(self, content: bytes) -> None:
        if self.path.is_symlink() or self.project.is_symlink():
            raise RuntimeError("project .env path is unsafe")
        descriptor, name = tempfile.mkstemp(prefix=".env.studio-", dir=self.project)
        temporary = Path(name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)
