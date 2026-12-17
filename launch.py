#!/usr/bin/env python3
"""Supervise one project-bound backend and desktop window at a time."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from typing import Callable, NamedTuple, Optional, Tuple, Union

from app_paths import ensure_user_demo, inside_app_bundle
from local_access import LISTEN_FD_ENV, READY_PATH, SECRET_ENV, WINDOW_ENV, bootstrap_url, readiness_proof
from remote_workspace import RemoteSession, RemoteTarget
from runtime_resolver import SUPPORTED_SEEKNAL_VERSION, resolve_runtime

ROOT = Path(__file__).resolve().parent
PRIVATE_ENV = {
    "SEEKNAL_STUDIO_BASELINE_RECEIPT", "SEEKNAL_STUDIO_BASELINE_NONCE",
    "SEEKNAL_STUDIO_CONTROL_FILE", "SEEKNAL_STUDIO_CONTROL_NONCE", SECRET_ENV, LISTEN_FD_ENV,
}
GOVERNANCE_URLS = ("ATLAS_API_URL", "ATLAS_PORTAL_URL")
WINDOW_ENVIRONMENT_KEYS = {
    "HOME", "PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TMPDIR",
    "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
    "USER", "LOGNAME", "SHELL", "TERM", "__CF_USER_TEXT_ENCODING",
}
RECONNECT_WINDOW_SECONDS = 300
# After a computer wakes up, its network needs a moment.
RECONNECT_TRY_SECONDS = 60
RECONNECT_PAUSE_SECONDS = 3
# The first start of a new build can be slow: the bundle's first execution is
# scanned by Gatekeeper, and its first imports read cold, freshly scanned
# files. The window shows a preparing page meanwhile, so a long wait is visible
# and bounded rather than an unexplained failure.
STARTUP_TIMEOUT_SECONDS = 180
REMOTE_STARTUP_TIMEOUT_SECONDS = 60
# Webframe opens this private file at once; launch.py rewrites it to follow the
# service's progress, and the page reloads it until it redirects to the service.
WINDOW_PAGE = "studio-window.html"
PREPARING_TITLE = "Preparing Seeknal Studio for first use…"
# A normal start finishes well before this; only a slow (first) start shows the
# first-use explanation instead of a plain "Starting" line.
FIRST_USE_AFTER_SECONDS = 5
# How a closed window ends: Webframe exits 0 when its window closes, and dies
# of SIGTERM before it installs its handler (about 0.3 s after start). Any
# other status means it failed. An exit 0 this soon after opening is noted,
# not failed: it cannot be told from a deliberate close.
WINDOW_CLOSE_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
WINDOW_EARLY_EXIT_SECONDS = 2
PILOT_AUTHORITY_ARTIFACTS = (
    "seeknal_project.yml", "data/orders.csv", "data/customers.csv",
    "seeknal/sources/orders.yml", "seeknal/sources/customers.yml",
    "SEEKNAL_ASK.md", "EXPECTED_OUTPUT.json",
)
PILOT_DEFINITIONS = {
    "sources/customers.yml", "sources/orders.yml", "transforms/customer_value_pilot.yml",
}


class PilotAuthority(NamedTuple):
    project: Path
    sha256: dict[str, str]
    definitions: frozenset[str]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


# No proxies and no redirects: the probe only ever talks to the launcher's socket.
_PROBE = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class StartupCancelled(Exception):
    """The window was closed before the service became ready."""


def _probe_once(url: str, secret: str) -> Optional[bool]:
    """One readiness attempt: True when proven, None when not answering yet."""
    challenge = secrets.token_hex(16)
    try:
        with _PROBE.open(f"{url}{READY_PATH}?challenge={challenge}", timeout=5) as response:
            proof = json.load(response).get("proof")
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return None
    return isinstance(proof, str) and hmac.compare_digest(proof, readiness_proof(secret, challenge))


def wait_ready(
    process: subprocess.Popen, url: str, secret: str, timeout: float = STARTUP_TIMEOUT_SECONDS,
    cancelled: Optional[Callable[[], bool]] = None,
) -> None:
    """Wait until the service proves it holds ``secret``; the probe never sends it.

    A probe blocks while the service is still importing (the launcher's socket
    queues the connection), so it runs on a helper thread and this loop keeps
    noticing a closed window or an exited service at once.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancelled is not None and cancelled():
            raise StartupCancelled
        if process.poll() is not None:
            raise RuntimeError(f"Studio service exited ({process.returncode}); see the service log")
        result: list[Optional[bool]] = []
        attempt = threading.Thread(target=lambda: result.append(_probe_once(url, secret)), daemon=True)
        attempt.start()
        while attempt.is_alive() and time.monotonic() < deadline:
            attempt.join(0.1)
            if cancelled is not None and cancelled():
                raise StartupCancelled
            if process.poll() is not None:
                raise RuntimeError(f"Studio service exited ({process.returncode}); see the service log")
        if result and result[0] is True:
            return
        if result and result[0] is False:
            raise RuntimeError("The service on the Studio port could not prove it belongs to this launch")
        time.sleep(0.15)
    raise RuntimeError(f"Studio service did not become ready within {timeout:g} seconds")


_PAGE_STYLE = (
    "html{color-scheme:light dark}body{margin:0;min-height:100vh;display:flex;align-items:center;"
    "justify-content:center;font:15px/1.5 -apple-system,BlinkMacSystemFont,'Helvetica Neue',sans-serif;"
    "background:#f6f7f9;color:#1d2330}main{max-width:34rem;padding:2rem}h1{font-size:1.35rem;"
    "font-weight:600;margin:0 0 .5rem}p{margin:.4rem 0;color:#4a5263}code{font-size:.85em;word-break:break-all}"
    "@media (prefers-color-scheme:dark){body{background:#16181d;color:#e7e9ee}p{color:#a9b0bf}}"
)


def window_page(state: str, *, url: str = "", started: float = 0.0, message: str = "", log: str = "") -> str:
    """The private page Webframe shows before the service can: preparing, ready or failed.

    It carries no secret and loads nothing: it reloads itself from disk until
    launch.py rewrites it into a redirect to the service (whose own refusal
    page then bootstraps the window's cookie) or into an error.
    """
    head = f'<!doctype html><html lang="en"><meta charset="utf-8"><title>Seeknal Studio</title><style>{_PAGE_STYLE}</style>'
    if state == "ready":
        target = html.escape(url, quote=True)
        return (
            f'{head}<meta http-equiv="refresh" content="0;url={target}/">'
            f'<main><h1>Opening Seeknal Studio…</h1><p><a href="{target}/">Continue</a></p></main>\n'
        )
    if state == "failed":
        return (
            f"{head}<main data-state=\"failed\"><h1>Seeknal Studio could not start</h1>"
            f"<p>{html.escape(message)}</p>"
            + (f"<p>Details are in the service log:<br><code>{html.escape(log)}</code></p>" if log else "")
            + "<p>Close this window to quit, then open Seeknal Studio again.</p></main>\n"
        )
    detail = html.escape(message) if message else ""
    started_ms = int(started * 1000)
    return (
        f'{head}<meta http-equiv="refresh" content="1">'
        f'<main data-state="preparing"><h1 id="title">Starting Seeknal Studio…</h1>'
        f'<p id="detail">{detail}</p>'
        f'<p id="first-use" hidden>The first start after installing or updating takes longer while macOS checks '
        f'the app and Studio loads it for the first time. This window opens Studio as soon as it is ready.</p>'
        f'<p id="elapsed"></p></main>'
        f"<script>(function(){{var s=Math.max(0,Math.round((Date.now()-{started_ms})/1000));"
        f"if(s>={FIRST_USE_AFTER_SECONDS}){{document.getElementById('title').textContent={json.dumps(PREPARING_TITLE, ensure_ascii=False)};"
        f"document.getElementById('first-use').hidden=false;"
        f"document.getElementById('elapsed').textContent=s+' s';}}}})();</script>\n"
    )


def write_window_page(path: Path, content: str) -> None:
    """Replace the window page atomically, so a reload never sees half a page."""
    descriptor, temporary = tempfile.mkstemp(prefix=".window-", suffix=".html", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def wait_closed(window: subprocess.Popen) -> None:
    while window.poll() is None:
        time.sleep(0.2)


def window_exit(window: subprocess.Popen, opened_at: float, log_path: Path) -> int:
    """The launcher's exit status once its window has ended: 0, or 1 if it failed."""
    status = window.poll()
    if status is not None and status < 0 and -status not in WINDOW_CLOSE_SIGNALS:
        try:
            name = signal.Signals(-status).name
        except ValueError:
            name = f"signal {-status}"
        print(f"The Studio window (Webframe) crashed with {name}; Studio quit.\nService log: {log_path}",
              file=sys.stderr, flush=True)
        return 1
    if status is not None and status > 0:
        print(f"The Studio window (Webframe) exited with status {status}; Studio quit.\nService log: {log_path}",
              file=sys.stderr, flush=True)
        return 1
    seconds = time.monotonic() - opened_at
    if seconds < WINDOW_EARLY_EXIT_SECONDS:
        print(f"The Studio window closed {seconds:.1f} s after it opened; Studio quit.\nService log: {log_path}",
              file=sys.stderr, flush=True)
    return 0


def clock() -> float:
    """Seconds that also pass while the computer sleeps, unlike time.monotonic()."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def awake() -> float:
    """Seconds without the time that the computer sleeps."""
    return time.monotonic()


def stop(process: Optional[subprocess.Popen]) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def consume_baseline(source: dict[str, str]) -> Tuple[dict[str, str], Optional[PilotAuthority]]:
    from project_service import validate_project

    environment = {key: value for key, value in source.items() if key not in PRIVATE_ENV}
    receipt_name = source.get("SEEKNAL_STUDIO_BASELINE_RECEIPT")
    expected_nonce = source.get("SEEKNAL_STUDIO_BASELINE_NONCE")
    if not receipt_name and not expected_nonce:
        return environment, None
    if not receipt_name or not expected_nonce:
        raise RuntimeError("incomplete private pilot baseline receipt")
    receipt = Path(receipt_name)
    try:
        if receipt.is_symlink() or not receipt.is_file() or receipt.stat().st_mode & 0o077:
            raise RuntimeError("private pilot baseline receipt is unsafe")
        value = json.loads(receipt.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("nonce") != expected_nonce:
            raise RuntimeError("private pilot baseline receipt is invalid")
        variables = value.get("governance")
        if not isinstance(variables, dict) or set(variables) != set(GOVERNANCE_URLS):
            raise RuntimeError("private pilot baseline receipt schema is invalid")
        for name in GOVERNANCE_URLS:
            record = variables[name]
            if not isinstance(record, dict) or set(record) != {"present", "value"}:
                raise RuntimeError("private pilot baseline receipt schema is invalid")
            if record["present"] is True and isinstance(record["value"], str):
                environment[name] = record["value"]
            elif record["present"] is False and record["value"] is None:
                environment.pop(name, None)
            else:
                raise RuntimeError("private pilot baseline receipt schema is invalid")
        proof = value.get("pilot_authority")
        if not isinstance(proof, dict) or set(proof) != {"sha256", "definitions"}:
            raise RuntimeError("private pilot authority proof is invalid")
        hashes = proof["sha256"]
        definitions = proof["definitions"]
        if (
            not isinstance(hashes, dict)
            or set(hashes) != set(PILOT_AUTHORITY_ARTIFACTS)
            or not all(isinstance(item, str) and len(item) == 64 for item in hashes.values())
            or not isinstance(definitions, list)
            or set(definitions) != PILOT_DEFINITIONS
        ):
            raise RuntimeError("private pilot authority proof is invalid")
        return environment, PilotAuthority(
            validate_project(value.get("pilot_project")),
            dict(hashes),
            frozenset(definitions),
        )
    finally:
        receipt.unlink(missing_ok=True)


def pilot_authority_matches(authority: PilotAuthority) -> bool:
    project = authority.project
    try:
        if project.is_symlink() or not project.is_dir():
            return False
        for relative in PILOT_AUTHORITY_ARTIFACTS:
            path = project / relative
            if path.is_symlink() or not path.is_file():
                return False
            if hashlib.sha256(path.read_bytes()).hexdigest() != authority.sha256[relative]:
                return False
        definitions = set()
        for path in (project / "seeknal").rglob("*"):
            if path.is_symlink():
                return False
            if path.is_file() and path.suffix in {".yml", ".yaml", ".py"}:
                definitions.add(path.relative_to(project / "seeknal").as_posix())
        return definitions == set(authority.definitions) == PILOT_DEFINITIONS
    except (OSError, KeyError):
        return False


def environment_for_project(
    baseline: dict[str, str], project: Path, authority: Optional[PilotAuthority],
) -> dict[str, str]:
    environment = dict(baseline)
    if authority is not None and project == authority.project and pilot_authority_matches(authority):
        for name in GOVERNANCE_URLS:
            environment.pop(name, None)
    return environment


def window_environment(source: dict[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in source.items()
        if key in WINDOW_ENVIRONMENT_KEYS or key.startswith("LC_")
    }


def read_switch(path: Path, nonce: str) -> Optional[Union[Path, RemoteTarget]]:
    from project_service import validate_project

    if not path.exists():
        return None
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise RuntimeError("project switch request is unsafe")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("nonce") != nonce:
            raise RuntimeError("project switch request is invalid")
        if "remote" in value:
            return RemoteTarget.from_json(value["remote"])
        return validate_project(value.get("project"))
    finally:
        path.unlink(missing_ok=True)


def write_access_link(private: Path, url: str) -> Path:
    """Keep the one-time browser link out of logs; developer tooling reads this file."""
    path = private / "access-url"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(url + "\n")
    return path


def open_system_browser(url: str, access_link: Path) -> bool:
    """Open the protected bootstrap URL, leaving a secret-safe manual fallback."""
    try:
        opened = webbrowser.open(url)
    except webbrowser.Error:
        opened = False
    if not opened:
        print(
            f"Default browser unavailable; read the private link from: {access_link}",
            file=sys.stderr, flush=True,
        )
    return opened


def remembered_project() -> Optional[Path]:
    from project_service import default_config_path, validate_project

    config = default_config_path()
    try:
        if config.is_symlink() or not config.is_file() or config.stat().st_mode & 0o077:
            return None
        value = json.loads(config.read_text(encoding="utf-8"))
        return validate_project(value.get("last"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None


def default_project() -> Path:
    from project_service import validate_project

    # An app's own demo is a read-only template; the user works on a copy.
    # The bundle is recognised by where this file sits, never by environment.
    demo = ROOT / "demo"
    return validate_project(str(ensure_user_demo(demo) if inside_app_bundle(ROOT) else demo))


def main() -> int:
    try:
        runtime = resolve_runtime()
    except RuntimeError as error:
        print(f"Seeknal SDK {SUPPORTED_SEEKNAL_VERSION} runtime is unavailable: {error}", file=sys.stderr)
        return 2
    if sys.version_info < (3, 10):
        os.execv(str(runtime.python), [str(runtime.python), str(Path(__file__).resolve()), *sys.argv[1:]])

    from project_service import new_control_nonce, validate_project

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, help="Explicit local project; defaults to the last project or included demo")
    parser.add_argument("--port", type=int, default=0, help="Loopback port, 0 selects an available port")
    parser.add_argument("--browser", action="store_true", help="Use the system browser instead of Webframe")
    parser.add_argument(
        "--no-open", action="store_true",
        help="With --browser, keep the managed web app running without opening a browser",
    )
    parser.add_argument("--webframe", type=Path, help="Path to a Webframe executable")
    args = parser.parse_args()
    if args.no_open and not args.browser:
        parser.error("--no-open requires --browser")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        baseline, pilot_authority = consume_baseline(os.environ.copy())
        project = validate_project(str(args.project)) if args.project else (remembered_project() or default_project())
        runtime = resolve_runtime(environ=baseline)
    except (OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))
    binary = args.webframe or Path(baseline.get("SEEKNAL_WEBFRAME", ROOT / "bin" / "webframe"))
    if not binary.is_file():
        binary = ROOT.parent / "webframe-evaluation" / "bin" / "webframe"
    if not args.browser and not binary.is_file():
        parser.error("Webframe missing. Set SEEKNAL_WEBFRAME or launch with --browser")
    try:
        # Owned for the whole launch and handed to every service incarnation,
        # so no other local user can take the port during a restart.
        listener = socket.create_server(("127.0.0.1", args.port))
    except OSError as error:
        parser.error(f"cannot listen on 127.0.0.1:{args.port}: {error}")
    port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    log_dir = Path.home() / "Library" / "Logs" / "Seeknal Studio" if sys.platform == "darwin" else Path.home() / ".local" / "state" / "seeknal-studio"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"studio-{port}.log"
    server = window = None
    window_opened = 0.0
    session: Optional[RemoteSession] = None
    browser_opened = False
    notice: Optional[str] = None
    target: Union[Path, RemoteTarget] = project
    reconnected_at: dict[str, float] = {}

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, interrupted)
    try:
        with tempfile.TemporaryDirectory(prefix="seeknal-studio-") as private_name, log_path.open("a") as log:
            os.fchmod(log.fileno(), 0o600)  # Other users of this computer do not need it.
            private = Path(private_name)
            os.chmod(private, 0o700)
            control = private / "switch.json"
            nonce = new_control_nonce()
            # One browser secret per app launch: workspace switches and
            # reconnects restart the service on the same port with the same
            # secret, so the open page's cookie keeps working.
            ui_secret = secrets.token_urlsafe(32)
            access_link = write_access_link(private, bootstrap_url(ui_secret, port))
            page = private / WINDOW_PAGE

            def window_closed() -> bool:
                return window is not None and window.poll() is not None

            retry_until = 0.0  # Until when a lost connection is tried again.
            while True:
                remote = isinstance(target, RemoteTarget)
                write_window_page(page, window_page(
                    "preparing", started=time.time(),
                    message=f"Opening remote workspace {target.location}…" if remote else "",
                ))
                if window is None and not args.browser:
                    # Open the window before the service's slow start, on the
                    # private page; never put the secret on the command line
                    # (other users can read it there). Webframe exposes WF_*
                    # as page globals for the service's bootstrap page.
                    window_env = window_environment(baseline)
                    window_env[WINDOW_ENV] = ui_secret
                    window = subprocess.Popen(
                        [str(binary.resolve()), "-w", "1584x992", str(page)],
                        cwd=ROOT, env=window_env, stdout=log, stderr=log,
                    )
                    window_opened = time.monotonic()
                    print(f"Preparing Seeknal Studio: {url}", flush=True)
                if isinstance(target, RemoteTarget):
                    print(f"Opening remote workspace {target.location}…", flush=True)
                    session = RemoteSession(target, log=log, socket_dir=private)
                    try:
                        session.start()
                    except (OSError, RuntimeError) as error:
                        session = None
                        if window_closed():
                            return window_exit(window, window_opened, log_path)
                        if awake() < retry_until:
                            print(f"Could not reconnect yet: {error}", file=sys.stderr, flush=True)
                            time.sleep(RECONNECT_PAUSE_SECONDS)
                            continue
                        notice = f"Could not open remote workspace {target.name or target.location}: {error}"
                        print(notice, file=sys.stderr, flush=True)
                        target = project
                        continue
                    if window_closed():
                        # Closed while SSH was connecting: quit without starting the gateway.
                        session.stop()
                        session = None
                        return window_exit(window, window_opened, log_path)
                    env = dict(baseline)
                    env.update(session.gateway_environment())
                    entrypoint = ROOT / "remote_gateway.py"
                    label = f"ssh {target.location}"
                else:
                    project = target
                    env = environment_for_project(baseline, project, pilot_authority)
                    if (
                        pilot_authority is not None
                        and project == pilot_authority.project
                        and not pilot_authority_matches(pilot_authority)
                    ):
                        print(
                            "Verified pilot authority changed; preserving the normal governance environment.",
                            file=sys.stderr,
                            flush=True,
                        )
                    env.update({
                        "SEEKNAL_STUDIO_PROJECT": str(project),
                        "SEEKNAL_RUNTIME_PYTHON": str(runtime.python),
                    })
                    entrypoint = ROOT / "server.py"
                    label = str(project)
                env.update({
                    "SEEKNAL_STUDIO_PORT": str(port),
                    "SEEKNAL_STUDIO_CONTROL_FILE": str(control), "SEEKNAL_STUDIO_CONTROL_NONCE": nonce,
                    SECRET_ENV: ui_secret, LISTEN_FD_ENV: str(listener.fileno()),
                })
                if notice:
                    env["SEEKNAL_STUDIO_NOTICE"] = notice
                notice = None
                # The previous incarnation has exited (stop() waits), so only
                # one service accepts on the shared socket at a time.
                server = subprocess.Popen(
                    [str(runtime.python), str(entrypoint)],
                    cwd=ROOT, env=env, stdout=log, stderr=log, pass_fds=(listener.fileno(),),
                )
                try:
                    wait_ready(
                        server, url, ui_secret,
                        timeout=REMOTE_STARTUP_TIMEOUT_SECONDS if session is not None else STARTUP_TIMEOUT_SECONDS,
                        cancelled=window_closed,
                    )
                except StartupCancelled:
                    # Closing the window while Studio prepares quits, as it does later.
                    return window_exit(window, window_opened, log_path)
                except (OSError, RuntimeError) as error:
                    if session is None:
                        stop(server)
                        server = None
                        print(f"{error}\nService log: {log_path}", file=sys.stderr, flush=True)
                        if window is None:
                            return 1
                        # Say why in the window rather than letting it vanish;
                        # nothing but the window runs while it shows the error.
                        write_window_page(page, window_page("failed", message=str(error), log=str(log_path)))
                        wait_closed(window)
                        return 1
                    stop(server)
                    server = None
                    session.stop()
                    session = None
                    if awake() < retry_until:
                        print(f"Could not reconnect yet: {error}", file=sys.stderr, flush=True)
                        time.sleep(RECONNECT_PAUSE_SECONDS)
                        continue
                    notice = f"Could not open remote workspace {target.name or target.location}: {error}"
                    print(notice, file=sys.stderr, flush=True)
                    target = project
                    continue
                retry_until = 0.0
                print(
                    f"Seeknal Studio: {url}\nProject: {label}\nService log: {log_path}\nAccess link file: {access_link}",
                    flush=True,
                )
                if args.browser:
                    if not browser_opened:
                        print(
                            "Note: --browser isolates Studio less on shared machines; the app window is the protected path.",
                            file=sys.stderr, flush=True,
                        )
                        if args.no_open:
                            print(
                                f"Browser auto-open disabled; read the private link from: {access_link}",
                                flush=True,
                            )
                        else:
                            open_system_browser(bootstrap_url(ui_secret, port), access_link)
                        browser_opened = True
                else:
                    write_window_page(page, window_page("ready", url=url))
                selected = None
                lost = False
                while selected is None:
                    if session is not None and (server.poll() is not None or not session.alive()):
                        # Reconnect at most once per window; a repeated loss
                        # (crash loop, unreachable host) falls back to the last
                        # local project with a visible notice. The window stays
                        # open: its page holds what the user has not saved.
                        lost = True
                        location = session.target.location
                        now = clock()
                        if now - reconnected_at.get(location, -RECONNECT_WINDOW_SECONDS) >= RECONNECT_WINDOW_SECONDS:
                            reconnected_at[location] = now
                            retry_until = awake() + RECONNECT_TRY_SECONDS
                            print(f"Lost SSH session to {location}; reconnecting…", file=sys.stderr, flush=True)
                            selected = session.target
                        else:
                            notice = f"Lost connection to remote workspace {session.target.name or session.target.location}; reopened the last local project"
                            print(notice, file=sys.stderr, flush=True)
                            selected = project
                        break
                    if server.poll() is not None:
                        raise RuntimeError(f"Studio service exited ({server.returncode}); see the service log")
                    if window is not None and window.poll() is not None:
                        return window_exit(window, window_opened, log_path)
                    selected = read_switch(control, nonce)
                    if selected is None:
                        time.sleep(0.1)
                if not lost:
                    stop(window)
                    window = None
                stop(server)
                server = None
                if session is not None:
                    session.stop()
                    session = None
                target = selected
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError) as exc:
        print(f"{exc}\nService log: {log_path}", file=sys.stderr)
        return 1
    finally:
        stop(window)
        stop(server)
        if session is not None:
            session.stop()
        listener.close()


if __name__ == "__main__":
    raise SystemExit(main())
