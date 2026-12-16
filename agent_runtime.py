#!/usr/bin/env python3
"""Studio-owned authenticated supervisor for the local Seeknal agent worker."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import secrets
import signal
import stat
import subprocess
import threading
import tempfile
import time
from collections.abc import Callable
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlsplit
import uuid

from runtime_resolver import SUPPORTED_SEEKNAL_VERSION


CONFIG_KEYS = ("provider", "model", "base_url", "api_key_file")
# Studio ships without an AI provider: until the user saves one, nothing is
# probed and the agent reports that it is not configured.
UNCONFIGURED: dict[str, str] = dict.fromkeys(CONFIG_KEYS, "")
NOT_CONFIGURED_MESSAGE = "No AI provider is configured. Choose one in Configuration → Owned local agent."
PROVIDERS = ("openai", "anthropic", "google", "ollama")
OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434/v1"
MAX_MODEL_LENGTH = 200
MAX_BASE_URL_LENGTH = 500


def _loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _normalize_base_url(value: str) -> str:
    if len(value) > MAX_BASE_URL_LENGTH or not value.isprintable() or any(char.isspace() for char in value):
        raise ValueError("base URL must be a single printable URL up to 500 characters")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("base URL must start with http:// or https:// and name a host")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("base URL must not contain credentials, a query, or a fragment")
    if parts.scheme == "http" and not _loopback_host(parts.hostname):
        raise ValueError("base URL must use https unless the host is this machine (localhost)")
    try:
        parts.port
    except ValueError as error:
        raise ValueError("base URL port is invalid") from error
    return value.rstrip("/")


def normalize_agent_config(payload: dict) -> dict[str, str]:
    """Validate non-secret provider settings; the key file itself is checked separately."""
    if not isinstance(payload, dict):
        raise ValueError("agent configuration must be an object")
    provider = payload.get("provider")
    if provider not in PROVIDERS:
        raise ValueError(f"provider must be one of: {', '.join(PROVIDERS)}")
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model is required")
    model = model.strip()
    if len(model) > MAX_MODEL_LENGTH or not model.isprintable():
        raise ValueError("model must be printable text up to 200 characters")
    base_url = payload.get("base_url") or ""
    if not isinstance(base_url, str):
        raise ValueError("base URL must be text")
    base_url = base_url.strip()
    if provider == "google" and base_url:
        raise ValueError("Google Gemini does not take a base URL")
    if provider == "ollama" and not base_url:
        base_url = OLLAMA_DEFAULT_BASE_URL
    if base_url:
        base_url = _normalize_base_url(base_url)
    key_file = payload.get("api_key_file") or ""
    if not isinstance(key_file, str):
        raise ValueError("API key file must be a path")
    key_file = key_file.strip()
    if provider == "ollama":
        key_file = ""
    elif not key_file:
        raise ValueError("API key file is required for this provider")
    elif "\0" in key_file or len(key_file) > 4096:
        raise ValueError("API key file path is invalid")
    return {"provider": provider, "model": model, "base_url": base_url, "api_key_file": key_file}


MAX_KEY_FILE_BYTES = 4096
WORKER_STARTUP_SECONDS = 150


def read_key_file(path_value: str) -> tuple[Path, str]:
    """Read a provider key file after the owner-only file checks.

    The file must hold one short token on one line, so a private key or other
    secret file (for example ~/.ssh/id_ed25519) is refused. The checks and the
    read use one descriptor opened without following a final symlink, and at
    most MAX_KEY_FILE_BYTES + 1 bytes are read. Errors never quote the content.
    """
    raw = Path(path_value).expanduser()
    if raw.is_symlink():
        raise ValueError("API key file must not be a symlink")
    path = raw.resolve()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise ValueError("API key file is missing or unsafe") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("API key file is missing or unsafe")
        if info.st_mode & 0o077:
            raise ValueError("API key file permissions must be owner-only (chmod 600)")
        data = b""
        while len(data) <= MAX_KEY_FILE_BYTES:
            chunk = os.read(descriptor, MAX_KEY_FILE_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(descriptor)
    if len(data) > MAX_KEY_FILE_BYTES:
        raise ValueError("API key file is larger than 4 KB; it must hold only the key")
    try:
        key = data.decode("utf-8").strip()
    except UnicodeError:
        raise ValueError("API key file must hold only the key as text") from None
    if not key:
        raise ValueError("API key file is empty")
    if any(char.isspace() for char in key) or not key.isprintable():
        raise ValueError("API key file must hold only the key, on one line without spaces")
    return path, key


def check_key_file(path_value: str) -> Path:
    """Return the key file's resolved path after the owner-only file checks."""
    return read_key_file(path_value)[0]


def default_config_path() -> Path:
    return Path.home() / "Library" / "Application Support" / "Seeknal Studio" / "agent.json"


def load_saved_config(config_path: Path) -> tuple[dict[str, str], str | None]:
    """Return the saved non-secret settings (UNCONFIGURED if none) and any load error."""
    config = dict(UNCONFIGURED)
    if not (config_path.exists() or config_path.is_symlink()):
        return config, None
    try:
        if config_path.is_symlink() or not config_path.is_file():
            raise ValueError("saved agent configuration path is unsafe")
        if config_path.stat().st_mode & 0o077:
            raise ValueError("saved agent configuration permissions must be owner-only")
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        # Earlier Studio versions saved exactly these four keys; such a file
        # (an OpenAI-compatible endpoint with its own base URL) loads unchanged.
        if not isinstance(loaded, dict) or set(loaded) != set(CONFIG_KEYS):
            raise ValueError("saved agent configuration schema is invalid")
        if not all(isinstance(loaded[key], str) for key in CONFIG_KEYS):
            raise ValueError("saved agent configuration values are invalid")
        try:
            return normalize_agent_config(loaded), None
        except ValueError as error:
            raise ValueError(f"saved agent configuration is invalid: {error}") from error
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        return config, str(error)
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_TURN_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_QUESTION_ID = re.compile(r"^[0-9a-f]{32}$")
_EXPECTED_TOOLS = {
    "read_pipeline", "search_pipelines", "search_project_files", "draft_node", "write_draft",
    "ask_user",
    "find_pipeline_nodes", "focus_pipeline_node", "propose_editor_edit",
}
TURN_ACTIVE_SECONDS = 600
MAX_EDITOR_CONTEXT_BYTES = 256 * 1024
MAX_EDITOR_PROPOSAL_BYTES = 300_000
MAX_AGENT_REQUEST_BYTES = 2_000_000


class EditorContext(TypedDict):
    path: str
    content: str


class AgentContext(TypedDict):
    mode: str
    node_id: NotRequired[str]
    editor: NotRequired[EditorContext]


def validate_agent_context(context: object) -> AgentContext | None:
    if context is None:
        return None
    if not isinstance(context, dict) or context.get("mode") not in ("ask", "build", "edit"):
        raise ValueError("Agent context must specify ask, build, or edit mode")
    mode = context["mode"]
    normalized: AgentContext = {"mode": mode}
    node_id = context.get("node_id")
    if node_id is not None:
        if (
            not isinstance(node_id, str) or not 0 < len(node_id) <= 300
            or not node_id.isprintable() or any(char in node_id for char in "/\\")
        ):
            raise ValueError("Invalid agent node context")
        normalized["node_id"] = node_id
    if mode == "edit":
        editor = context.get("editor")
        if not isinstance(editor, dict):
            raise ValueError("Edit mode requires an open pipeline file")
        path, content = editor.get("path"), editor.get("content")
        if (
            not isinstance(path, str) or not path.isprintable() or "\\" in path
            or not path.startswith(("seeknal/", ".seeknal/drafts/"))
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or Path(path).suffix not in {".yml", ".yaml", ".py"}
            or not isinstance(content, str) or "\0" in content
            or len(content.encode()) > MAX_EDITOR_CONTEXT_BYTES
        ):
            raise ValueError("Invalid editor context or buffer exceeds the 256 KB limit")
        normalized["editor"] = {"path": path, "content": content}
    elif context.get("editor") is not None:
        raise ValueError("Editor content is accepted only in edit mode")
    return normalized


def _fingerprint(project: Path) -> str:
    digest = hashlib.sha256()
    paths = [project / "seeknal_project.yml"]
    paths.extend((project / "seeknal").glob("**/*"))
    paths.extend((project / "data").glob("**/*"))
    for path in sorted(path for path in paths if path.is_file() and not path.is_symlink()):
        digest.update(path.relative_to(project).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


_DRAFT_PATH = re.compile(r"^\.seeknal/drafts/draft_[A-Za-z_]+_[A-Za-z0-9_]+\.(?:yml|yaml|py)$")


def _announced_drafts(turn: dict) -> list[str]:
    paths = []
    for event in turn.get("events", []):
        path = (event.get("data") or {}).get("path") if event.get("type") == "draft_written" else None
        if isinstance(path, str) and _DRAFT_PATH.fullmatch(path) and path not in paths:
            paths.append(path)
    return paths[:16]


class AgentRuntime:
    """Own one draft-only worker and expose asynchronous, pollable turns."""

    def __init__(
        self,
        project_path: Path,
        python: Path,
        worker_path: Path,
        signal_root: Path | None = None,
        sdk_root: Path | None = None,
        sdk_version: str | None = None,
        sdk_module_file: Path | None = None,
        execution_lock: threading.Lock | None = None,
        config_path: Path | None = None,
        before_start: Callable[[], None] | None = None,
    ) -> None:
        self.project = project_path.resolve()
        self.before_start = before_start
        # Preserve the selected virtualenv executable path. Resolving a venv's
        # python symlink to its base interpreter drops that venv's site-packages.
        self.python = Path(os.path.abspath(os.path.expanduser(str(python))))
        self.worker_path = worker_path.resolve()
        # signal_root is retained only for explicit legacy test callers.
        self.sdk_root = (sdk_root or signal_root or self.python.parents[2]).resolve()
        self.sdk_version = sdk_version
        self.sdk_module_file = sdk_module_file.resolve() if sdk_module_file else None
        self.execution_lock = execution_lock or threading.Lock()
        self.config_path = (config_path or default_config_path()).expanduser()
        self._lock = threading.RLock()
        self._startup_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._answer_lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._pending: dict[str, tuple[int, queue.Queue]] = {}
        self._request_sessions: dict[str, tuple[int, str, str]] = {}
        self._generation = 0
        self._process_generation: int | None = None
        self._turns: dict[tuple[str, str], dict] = {}
        self._latest_turn: dict[str, str] = {}
        self._config_load_error: str | None = None
        self._config = self._load_config()
        self._identity: dict | None = None
        self._error: str | None = None
        self._nonce: str | None = None
        self._last_start_attempt = 0.0

    def _load_config(self) -> dict:
        config, self._config_load_error = load_saved_config(self.config_path)
        return self._runtime_config(config)

    def _runtime_config(self, settings: dict) -> dict:
        return {**settings, "sdk_root": str(self.sdk_root), "expected_seeknal_version": SUPPORTED_SEEKNAL_VERSION}

    def _persist(self, settings: dict) -> None:
        parent = self.config_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".agent-", dir=parent)
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                descriptor = -1
                json.dump(settings, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.config_path)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)
        os.chmod(self.config_path, 0o600)

    def configure(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("agent configuration must be an object")
        unknown = set(payload) - set(CONFIG_KEYS)
        if unknown:
            raise ValueError(f"unknown agent configuration field: {sorted(unknown)[0]}")
        # A provider change starts from that provider's own settings, never
        # from another provider's base URL or key file.
        if "provider" in payload and payload["provider"] != self._config["provider"]:
            candidate = {"provider": payload["provider"]}
        else:
            candidate = {key: self._config[key] for key in CONFIG_KEYS}
        candidate.update(payload)
        persisted = normalize_agent_config(candidate)
        if persisted["provider"] != "ollama":
            persisted["api_key_file"] = str(check_key_file(persisted["api_key_file"]))
        parent = self.config_path.parent
        if parent.is_symlink() or self.config_path.is_symlink():
            raise ValueError("agent configuration path is unsafe")
        # Verify the candidate before saving it: a candidate that fails (a
        # missing client package, a wrong model) never replaces the settings
        # that worked. Only a verified candidate is written.
        with self._lock:
            previous = self._config
            previous_load_error = self._config_load_error
            self._config = self._runtime_config(persisted)
            self._config_load_error = None
            self._error = None
            self._last_start_attempt = 0.0
            self._stop_worker()
        try:
            self._start_worker()
            self._persist(persisted)
        except Exception as error:
            with self._lock:
                self._stop_worker()
                self._config = previous
                self._config_load_error = previous_load_error
                self._error = None
                self._last_start_attempt = 0.0
            reason = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
            outcome = "the previous agent settings were kept" if previous.get("provider") else "the new agent settings were not saved"
            raise RuntimeError(f"{reason[-900:]} ({outcome})") from None
        return self.status()

    def _child_environment(self) -> dict[str, str]:
        keep = ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR")
        environment = {key: os.environ[key] for key in keep if key in os.environ}
        environment["PYTHONUNBUFFERED"] = "1"
        # The worker holds the provider key: no user site-packages, and no
        # bytecode written next to an app-bundled runtime.
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["PYTHONNOUSERSITE"] = "1"
        return environment

    def _validate_key_file(self) -> None:
        if self._config.get("provider") == "ollama":
            return
        try:
            check_key_file(str(self._config.get("api_key_file", "")))
        except ValueError as error:
            raise RuntimeError(f"configured {error}") from error

    def _key_file_valid(self) -> bool:
        try:
            self._validate_key_file()
            return True
        except (OSError, UnicodeError, RuntimeError):
            return False

    def _start_worker(self, timeout: float = WORKER_STARTUP_SECONDS) -> None:
        with self._startup_lock:
            try:
                self._start_worker_serialized(timeout)
            except Exception:
                with self._lock:
                    self._stop_worker()
                raise

    def _start_worker_serialized(self, timeout: float) -> None:
        with self._lock:
            if self._config_load_error:
                raise RuntimeError(self._config_load_error)
            if not self._config.get("provider"):
                raise RuntimeError(NOT_CONFIGURED_MESSAGE)
            self._validate_key_file()
            if self._process is not None and self._process.poll() is None and self._identity:
                if self._identity.get("project_fingerprint") == _fingerprint(self.project):
                    return
                # A project mutation invalidates the worker's authenticated
                # context. Stop it and require a fresh nonce/HMAC handshake;
                # never relabel the existing identity with the new fingerprint.
                self._stop_worker()
            if self._error and time.monotonic() - self._last_start_attempt < 30:
                raise RuntimeError(self._error)
            self._last_start_attempt = time.monotonic()
            self._stop_worker()
            if not self.project.is_dir() or not (self.project / "seeknal_project.yml").is_file():
                raise RuntimeError("selected project is not a Seeknal project")
            token = secrets.token_hex(32)
            nonce = secrets.token_hex(16)
            if self.before_start is not None:
                self.before_start()
            process = subprocess.Popen(
                [str(self.python), str(self.worker_path)],
                cwd=self.project,
                env=self._child_environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            self._process = process
            self._generation += 1
            generation = self._generation
            self._process_generation = generation
            hello_queue: queue.Queue = queue.Queue(maxsize=1)
            hello_key = f"__hello__:{generation}"
            self._pending[hello_key] = (generation, hello_queue)
            self._reader = threading.Thread(
                target=self._read_stdout,
                args=(process, generation, hello_key), daemon=True,
            )
            self._stderr_reader = threading.Thread(
                target=self._drain_stderr, args=(process,), daemon=True,
            )
            self._reader.start()
            self._stderr_reader.start()
            self._write({
                "operation": "init",
                "project_path": str(self.project),
                "nonce": nonce,
                "token": token,
                "config": self._config,
            }, generation=generation)
        try:
            hello = hello_queue.get(timeout=timeout)
        except queue.Empty as error:
            self._stop_worker()
            raise RuntimeError(
                f"the agent worker did not finish its readiness checks within {timeout:.0f} s "
                "(the model may be too slow to answer the probe)"
            ) from error
        finally:
            with self._lock:
                self._pending.pop(hello_key, None)
        if hello.get("type") == "fatal":
            self._error = hello.get("error", "agent worker failed")
            self._stop_worker()
            raise RuntimeError(self._error)
        project_path = str(self.project)
        fingerprint = _fingerprint(self.project)
        expected = hmac.new(
            token.encode(), f"{nonce}\n{project_path}\n{fingerprint}".encode(), hashlib.sha256
        ).hexdigest()
        if (
            hello.get("type") != "hello"
            or hello.get("nonce") != nonce
            or hello.get("project_path") != project_path
            or hello.get("project_fingerprint") != fingerprint
            or hello.get("provider") != self._config["provider"]
            or hello.get("model") != self._config["model"]
            or hello.get("model_verified") is not True
            or hello.get("tool_calling_verified") is not True
            or hello.get("capabilities", {}).get("draft_only") is not True
            or set(hello.get("capabilities", {}).get("tools", [])) != _EXPECTED_TOOLS
            or (self.sdk_version is not None and hello.get("sdk_version") != self.sdk_version)
            or (
                self.sdk_module_file is not None
                and hello.get("sdk_module_file") != str(self.sdk_module_file)
            )
            or (
                self.sdk_version is not None
                and hello.get("expected_sdk_version") != SUPPORTED_SEEKNAL_VERSION
            )
            or not hmac.compare_digest(str(hello.get("proof", "")), expected)
        ):
            self._stop_worker()
            raise RuntimeError("agent worker identity verification failed")
        with self._lock:
            self._nonce = nonce
            self._identity = hello
            self._error = None

    def _read_stdout(
        self, process: subprocess.Popen, generation: int, hello_key: str,
    ) -> None:
        if process is None or process.stdout is None:
            return
        try:
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = hello_key if message.get("type") in {"hello", "fatal"} else message.get("request_id")
                waiter = None
                with self._lock:
                    pending = self._pending.get(key)
                    if pending is not None and pending[0] == generation:
                        if message.get("type") != "event":
                            waiter = pending[1]
                        else:
                            session_entry = self._request_sessions.get(str(key))
                            session_id = (
                                session_entry[1]
                                if session_entry is not None and session_entry[0] == generation
                                else None
                            )
                            turn_id = session_entry[2] if session_id and session_entry else None
                            turn = self._turns.get((session_id, turn_id)) if session_id and turn_id else None
                            if turn is not None and turn["status"] == "running":
                                event = message.get("event") or {}
                                data = event.get("data") or {}
                                question_id = data.get("question_id") if isinstance(data, dict) else None
                                if event.get("type") == "ask_user" and isinstance(question_id, str) \
                                        and _QUESTION_ID.fullmatch(question_id):
                                    turn["pending_question"] = data
                                elif event.get("type") == "ask_user_timeout" and turn.get("pending_question") \
                                        and turn["pending_question"].get("question_id") == question_id:
                                    turn["pending_question"] = None
                                turn["events"].append({
                                    "seq": len(turn["events"]),
                                    "type": event.get("type", "status"),
                                    "data": event.get("data") or {},
                                })
                if waiter is not None:
                    waiter.put(message)
        finally:
            with self._lock:
                waiters = [
                    waiter for pending_generation, waiter in self._pending.values()
                    if pending_generation == generation
                ]
                for waiter in waiters:
                    try:
                        waiter.put_nowait({"type": "fatal", "error": "agent worker exited"})
                    except queue.Full:
                        pass

    def _drain_stderr(self, process: subprocess.Popen) -> None:
        if process is None or process.stderr is None:
            return
        for _line in process.stderr:
            pass

    def _write(self, payload: dict, *, generation: int | None = None) -> None:
        with self._write_lock:
            process = self._process
            if process is None or process.stdin is None or process.poll() is not None:
                raise RuntimeError("agent worker is unavailable")
            if generation is not None and generation != self._process_generation:
                raise RuntimeError("agent worker generation changed")
            try:
                process.stdin.write(json.dumps(payload) + "\n")
                process.stdin.flush()
            except (OSError, ValueError) as error:
                raise RuntimeError("agent worker is unavailable") from error

    def status(self) -> dict:
        try:
            self._start_worker()
        except Exception as error:
            self._error = str(error)[-1000:]
        return self.peek_status()

    def peek_status(self) -> dict:
        """Return current readiness without starting or probing a provider."""
        with self._lock:
            identity = self._identity or {}
            current_fingerprint = _fingerprint(self.project)
            project_verified = bool(
                identity and identity.get("project_fingerprint") == current_fingerprint
            )
            return {
                "configured": bool(
                    not self._config_load_error and self._config.get("provider") and self._key_file_valid()
                ),
                "ready": bool(project_verified and self._process and self._process.poll() is None),
                "healthy": bool(self._identity and self._process and self._process.poll() is None),
                "project_verified": project_verified,
                "project_path": str(self.project),
                "project_fingerprint": identity.get("project_fingerprint"),
                **self.provider_identity(),
                "model_verified": bool(identity.get("model_verified")),
                "tool_calling_verified": bool(identity.get("tool_calling_verified")),
                "sdk_version": identity.get("sdk_version"),
                "sdk_module_file": identity.get("sdk_module_file"),
                "expected_sdk_version": identity.get("expected_sdk_version", SUPPORTED_SEEKNAL_VERSION),
                "identity_nonce": self._nonce,
                "capabilities": identity.get("capabilities", {"draft_only": True, "tools": []}),
                **({"error": self._error} if self._error else {}),
            }

    def provider_identity(self) -> dict[str, str]:
        """Non-secret provider settings: the key file path, never its content."""
        with self._lock:
            return {key: self._config[key] for key in CONFIG_KEYS}

    def start(
        self, question: str, session_id: str, turn_id: str | None = None, context: AgentContext | None = None,
    ) -> dict[str, Any]:
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question is required")
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("invalid session_id")
        resolved_turn_id = turn_id or uuid.uuid4().hex
        if not isinstance(resolved_turn_id, str) or not _TURN_ID.fullmatch(resolved_turn_id):
            raise ValueError("invalid turn_id")
        context = validate_agent_context(context)
        key = (session_id, resolved_turn_id)
        with self._lock:
            existing = self._turns.get(key)
            if existing is not None:
                return json.loads(json.dumps(existing))
            latest_id = self._latest_turn.get(session_id)
            current = self._turns.get((session_id, latest_id)) if latest_id else None
            if current and current["status"] == "running":
                raise ValueError("session already has an active turn")
            turn = {
                "session_id": session_id,
                "turn_id": resolved_turn_id,
                "status": "running",
                "events": [{"seq": 0, "type": "status", "data": {"state": "running"}}],
                "answer": None,
                "error": None,
                "pending_question": None,
            }
            self._turns[key] = turn
            self._latest_turn[session_id] = resolved_turn_id
        try:
            if self._identity and self._identity.get("project_fingerprint") != _fingerprint(self.project):
                with self._lock:
                    self._stop_worker()
            self._start_worker()
        except Exception as error:
            with self._lock:
                failed = self._turns[key]
                if failed["status"] == "running":
                    failed["status"] = "failed"
                    failed["error"] = str(error)[-1000:]
                    failed["events"].append({
                        "seq": len(failed["events"]), "type": "error",
                        "data": {"message": failed["error"]},
                    })
            raise
        with self._lock:
            generation = self._process_generation
            if generation is None:
                raise RuntimeError("agent worker generation is unavailable")
        threading.Thread(
            target=self._execute_turn,
            args=(question.strip(), session_id, resolved_turn_id, generation, context),
            daemon=True,
        ).start()
        created = self.get(session_id, resolved_turn_id)
        if created is None:
            raise RuntimeError("agent turn was not created")
        return created

    def _execute_turn(
        self, question: str, session_id: str, turn_id: str, generation: int, context: AgentContext | None = None,
    ) -> None:
        request_id = uuid.uuid4().hex
        waiter: queue.Queue = queue.Queue(maxsize=1)
        with self._lock:
            self._pending[request_id] = (generation, waiter)
            self._request_sessions[request_id] = (generation, session_id, turn_id)
        try:
            with self.execution_lock:
                with self._lock:
                    turn = self._turns.get((session_id, turn_id))
                    if turn is None or turn["status"] != "running":
                        return
                self._write({
                    "operation": "ask",
                    "request_id": request_id,
                    "session_id": session_id,
                    "question": question,
                    **({"context": context} if context is not None else {}),
                }, generation=generation)
                # Time spent waiting for the user to answer ask_user does not
                # count toward the turn's active-time limit.
                remaining = float(TURN_ACTIVE_SECONDS)
                last = time.monotonic()
                while True:
                    try:
                        response = waiter.get(timeout=1)
                        break
                    except queue.Empty:
                        now = time.monotonic()
                        with self._lock:
                            current = self._turns.get((session_id, turn_id))
                            waiting = bool(current and current.get("pending_question"))
                        if not waiting:
                            remaining -= now - last
                        last = now
                        if remaining <= 0:
                            # The worker is still inside the old turn; stop it
                            # so the next turn does not queue behind it.
                            with self._lock:
                                if self._process_generation == generation:
                                    self._stop_worker()
                            raise TimeoutError("agent turn timed out") from None
            with self._lock:
                turn = self._turns[(session_id, turn_id)]
                if turn["status"] == "cancelled":
                    return
                turn["pending_question"] = None
                if response.get("type") == "response" and response.get("ok"):
                    result = response.get("result") or {}
                    turn["events"].append({
                        "seq": len(turn["events"]), "type": "answer", "data": {"text": result.get("answer", "")}
                    })
                    turn["answer"] = result.get("answer", "")
                    for field in ("node_ids", "draft_paths"):
                        if isinstance(values := result.get(field), list):
                            turn[field] = [value for value in values[:16] if isinstance(value, str)]
                    editor = context.get("editor") if context else None
                    proposal = result.get("editor_proposal")
                    if editor and isinstance(proposal, dict) and proposal.get("path") == editor["path"]:
                        content = proposal.get("content")
                        if isinstance(content, str) and "\0" not in content and len(content.encode()) <= MAX_EDITOR_PROPOSAL_BYTES:
                            turn["editor_proposal"] = {"path": editor["path"], "content": content}
                    turn["status"] = "succeeded"
                else:
                    turn["status"] = "failed"
                    turn["error"] = str(response.get("error", "agent turn failed"))[-1000:]
                    if isinstance(values := response.get("draft_paths"), list):
                        turn["draft_paths"] = [value for value in values[:16] if isinstance(value, str)]
                    turn["events"].append({
                        "seq": len(turn["events"]), "type": "error", "data": {"message": turn["error"]}
                    })
        except Exception as error:
            with self._lock:
                turn = self._turns.get((session_id, turn_id))
                if turn and turn["status"] != "cancelled":
                    turn["status"] = "failed"
                    turn["pending_question"] = None
                    turn["error"] = str(error)[-1000:]
                    # A timed-out worker cannot report its drafts: use the ones it announced.
                    written = _announced_drafts(turn)
                    if written and not turn.get("draft_paths"):
                        turn["draft_paths"] = written
                    turn["events"].append({
                        "seq": len(turn["events"]), "type": "error", "data": {"message": turn["error"]}
                    })
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
                self._request_sessions.pop(request_id, None)

    def get(self, session_id: str, turn_id: str | None = None) -> dict | None:
        with self._lock:
            resolved_turn_id = turn_id or self._latest_turn.get(session_id)
            turn = self._turns.get((session_id, resolved_turn_id)) if resolved_turn_id else None
            return json.loads(json.dumps(turn)) if turn else None

    def answer(self, session_id: str, turn_id: str, question_id: str, answer: str) -> dict:
        """Deliver the user's answer to the turn's pending ask_user question."""
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("invalid session_id")
        if not isinstance(turn_id, str) or not _TURN_ID.fullmatch(turn_id):
            raise ValueError("invalid turn_id")
        if not isinstance(question_id, str) or not _QUESTION_ID.fullmatch(question_id):
            raise ValueError("invalid question_id")
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 2000:
            raise ValueError("answer must be 1-2000 characters")
        answer = answer.strip()

        def waiting_turn() -> dict:
            turn = self._turns.get((session_id, turn_id))
            pending = turn.get("pending_question") if turn else None
            if turn is None or turn["status"] != "running" or not pending \
                    or pending.get("question_id") != question_id:
                raise ValueError("this agent question is no longer waiting for an answer")
            return turn

        # Serialize answers so two clicks cannot both reach the worker; the
        # question stays pending until the write succeeds, so a failed write
        # can be retried.
        with self._answer_lock:
            with self._lock:
                waiting_turn()
                request = next((
                    (request_id, generation)
                    for request_id, (generation, request_session, request_turn) in self._request_sessions.items()
                    if request_session == session_id and request_turn == turn_id
                ), None)
                if request is None:
                    raise RuntimeError("agent turn is not attached to a worker")
            self._write({
                "operation": "answer", "request_id": request[0],
                "question_id": question_id, "answer": answer,
            }, generation=request[1])
            with self._lock:
                # The worker may already have resumed and finished the turn,
                # but if the question timed out first the answer was dropped.
                turn = self._turns[(session_id, turn_id)]
                if any(event["type"] == "ask_user_timeout" and event["data"].get("question_id") == question_id
                       for event in turn["events"]):
                    raise ValueError("the answer arrived after the question timed out")
                if (turn.get("pending_question") or {}).get("question_id") == question_id:
                    turn["pending_question"] = None
                turn["events"].append({
                    "seq": len(turn["events"]), "type": "user_answer",
                    "data": {"question_id": question_id, "text": answer},
                })
        resolved = self.get(session_id, turn_id)
        if resolved is None:
            raise RuntimeError("agent turn was not found")
        return resolved

    def ask(
        self, question: str, session_id: str, timeout: float = 600,
        turn_id: str | None = None,
    ) -> dict:
        started = self.start(question, session_id, turn_id=turn_id)
        resolved_turn_id = started["turn_id"]
        if started["status"] != "running":
            return started
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            turn = self.get(session_id, resolved_turn_id)
            if turn and turn["status"] != "running":
                return turn
            time.sleep(0.1)
        self.cancel(session_id, resolved_turn_id)
        raise TimeoutError("agent turn timed out")

    def cancel(self, session_id: str, turn_id: str | None = None) -> dict | None:
        with self._lock:
            resolved_turn_id = turn_id or self._latest_turn.get(session_id)
            turn = self._turns.get((session_id, resolved_turn_id)) if resolved_turn_id else None
            if turn is None:
                return None
            if turn["status"] == "running":
                turn["status"] = "cancelled"
                turn["pending_question"] = None
                turn["events"].append({
                    "seq": len(turn["events"]), "type": "status", "data": {"state": "cancelled"}
                })
                self._stop_worker()
            return json.loads(json.dumps(turn))

    def _stop_worker(self) -> None:
        process = self._process
        self._identity = None
        self._nonce = None
        self._process_generation = None
        if process is None:
            return
        self._process = None
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
            else:
                # The worker may have exited while a resistant descendant in
                # its process group remains alive.  Reap the whole owned group.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            for turn in self._turns.values():
                if turn["status"] == "running":
                    turn["status"] = "cancelled"
                    turn["pending_question"] = None
            self._stop_worker()
