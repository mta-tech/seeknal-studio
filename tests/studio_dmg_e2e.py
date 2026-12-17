#!/usr/bin/env python3
"""Build the unsigned Studio disk image and exercise the app from it and from copies of it.

The app's first launch from the read-only mounted image is timed through its
preparing window to a ready service and must finish within launch.py's
start-up limit; closing the window while the service is still starting must
stop everything. The app runs in place from the image and from a drag-style
copy (both through the relocatable harness with --app --in-place), starts with
the default demo from the read-only image, is assessed by Gatekeeper as a
quarantined copy (recorded, not required to pass while unsigned), and launches
through LaunchServices with open -n. Outputs default to a new temporary
directory; --output-dir and --receipt choose others, but never dist/ or
evidence/studio-v1/ of this checkout. The image never leaves the output directory.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import build_app  # noqa: E402
import build_dmg  # noqa: E402
import launch  # noqa: E402
from local_access import link_secret, read_access_link  # noqa: E402
import studio_relocatable_runtime_e2e as relocatable  # noqa: E402
import studio_v1_package_e2e as v1  # noqa: E402
from trusted_server import trust_beforehand  # noqa: E402


APP_NAME = build_dmg.APP_NAME
# Gatekeeper wording for a broken seal, as opposed to "not signed" or "unverified developer".
DAMAGED_MARKERS = (
    "damaged",
    "invalid signature",
    "code has no resources but signature indicates they must be present",
    "a sealed resource is missing or invalid",
)
# The first execution of never-seen code in a sealed bundle blocks inside the
# kernel (AppleSystemPolicy) while syspolicyd and XProtect scan the whole
# bundle. Measured on this 38.7k-file, ~1 GB app: 29-31 s from a plain USB
# HFS+ directory, 53 s (ULFO), 71 s (UDZO) and 82 s (UDRO) from a mounted
# image; afterwards the verdict is cached per code identity (0.3-0.7 s). The
# scan blocks the exec of Contents/MacOS/Seeknal Studio itself, so no app code
# runs during it; once launch.py runs it opens the window on a preparing page
# at once and allows the service launch.STARTUP_TIMEOUT_SECONDS to start. That
# first launch is recorded as its own step, so the relocatable harness's 60 s
# per-command timeouts keep measuring the app rather than Gatekeeper.
# FIRST_EXEC_TIMEOUT only tells a hang from a slow scan.
FIRST_EXEC_TIMEOUT = 300
XATTR = "/usr/bin/xattr"
STARTUP_LIMIT = launch.STARTUP_TIMEOUT_SECONDS
WINDOW_COMMAND = re.compile(r" -w \S+ (/.*/" + re.escape(launch.WINDOW_PAGE) + r")$")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default=os.environ.get("SEEKNAL_DMG_OUTPUT_DIR"))
    parser.add_argument("--receipt", default=os.environ.get("SEEKNAL_DMG_RECEIPT"))
    parser.add_argument("--uv-cache", default=os.environ.get("SEEKNAL_RELOCATABLE_UV_CACHE"))
    parser.add_argument("--app", help="package this built app instead of building one")
    parser.add_argument(
        "--allow-dirty", action="store_true", help="let build_dmg.py package from a dirty checkout"
    )
    parser.add_argument(
        "--allow-unsigned-app", action="store_true",
        help="record instead of require a passing codesign --verify (for apps built before ad-hoc signing)",
    )
    return parser.parse_args(argv)


def tool(argv: list[str], timeout: float = 600) -> dict[str, Any]:
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return {
        "argv": [Path(argv[0]).name, *argv[1:]],
        "exit_code": result.returncode,
        "stdout": result.stdout.strip()[-4000:],
        "stderr": result.stderr.strip()[-4000:],
    }


def spellings(path: Path) -> set[str]:
    return {str(path), os.path.realpath(path)}


def build(output_dir: Path, uv_cache: str | None) -> Path:
    uv = build_app.find_uv()
    if uv is None:
        raise AssertionError("uv is required to build the bundled runtime")
    built = output_dir / "build" / APP_NAME
    command = [
        sys.executable, str(ROOT / "build_app.py"), "--output", str(built),
        "--uv", uv, "--python-build", str(build_app.default_python_build(Path(uv))),
    ]
    if uv_cache:
        command += ["--uv-cache", str(build_app.output_path(uv_cache))]
    result = subprocess.run(
        command, cwd=output_dir, env=relocatable.build_environment(),
        capture_output=True, text=True, timeout=1800,
    )
    (output_dir / "build.log").write_text(result.stdout + result.stderr)
    if result.returncode != 0:
        raise AssertionError(f"build failed with exit {result.returncode}: {result.stderr[-1500:]}")
    return built


def gatekeeper_scans(since: str, bundle_id: str) -> list[dict[str, Any]]:
    """syspolicyd's first-execution scans of this bundle's code since *since*, paired by target."""
    log = subprocess.run(
        ["/usr/bin/log", "show", "--style", "compact", "--start", since, "--predicate",
         'process == "syspolicyd" AND eventMessage CONTAINS "GK "'],
        capture_output=True, text=True, timeout=600,
    ).stdout
    starts: dict[str, float] = {}
    scans = []
    for line in log.splitlines():
        match = re.search(
            r"(\d\d):(\d\d):(\d\d\.\d+) .*GK (performScan|evaluateScanResult): .*?path: (\w+)\), "
            r"\(team: .*?\), \(id: (.*?)\), \(bundle_id: (.*?)\)",
            line,
        )
        if not match:
            continue
        hours, minutes, seconds, kind, target, identifier, bundle = match.groups()
        stamp = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        if kind == "performScan":
            starts[target] = stamp
        elif target in starts and bundle_id in (identifier, bundle):
            scans.append({"id": identifier, "seconds": round(stamp - starts.pop(target), 2)})
    return scans


def launch_environment(workspace: Path) -> tuple[Path, dict[str, str]]:
    home = workspace / "home"
    home.mkdir(parents=True, mode=0o700)
    environment = v1.sanitized_environment(home)
    environment.update(PATH=relocatable.DESKTOP_PATH, UV_OFFLINE="1")
    return home, environment


class Output:
    """Collect a launcher's combined output without blocking."""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        self.descriptor = process.stdout.fileno()
        os.set_blocking(self.descriptor, False)
        self.data = bytearray()

    def read(self) -> str:
        while True:
            try:
                chunk = os.read(self.descriptor, 64 * 1024)
            except BlockingIOError:
                break
            if not chunk:
                break
            self.data.extend(chunk)
        return bytes(self.data).decode(errors="replace")


def wait_for_window(launcher: subprocess.Popen[str], app: Path, timeout: float) -> tuple[int, Path]:
    """The owned Webframe window and the private page it opened on, as soon as it exists."""
    webframe = spellings(app / "Contents" / "Resources" / "studio" / "bin" / "webframe")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if launcher.poll() is not None:
            raise AssertionError(f"launcher exited with {launcher.returncode} before opening its window")
        for pid, command in v1.descendants(launcher.pid).items():
            match = WINDOW_COMMAND.search(command)
            if match and any(path in command for path in webframe):
                return pid, Path(match.group(1))
        time.sleep(0.05)
    raise AssertionError(f"no Webframe window within {timeout} s")


def first_execution(app: Path, workspace: Path) -> dict[str, Any]:
    """Time the app's first full launch: Gatekeeper's scan, the preparing window, then the service."""
    home, environment = launch_environment(workspace)
    with (app / "Contents" / "Info.plist").open("rb") as source:
        bundle_id = plistlib.load(source)["CFBundleIdentifier"]
    since = time.strftime("%Y-%m-%d %H:%M:%S")
    started = time.monotonic()
    launcher = subprocess.Popen(
        [str(app / "Contents" / "MacOS" / "Seeknal Studio")],
        cwd=home, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    secret = ""
    try:
        _, page = wait_for_window(launcher, app, FIRST_EXEC_TIMEOUT)
        window_seconds = round(time.monotonic() - started, 2)
        preparing = page.read_text(encoding="utf-8")
        if launch.PREPARING_TITLE not in preparing or 'data-state="preparing"' not in preparing:
            raise AssertionError("the first window did not open on the preparing page")
        link = v1.read_link(launcher, timeout=FIRST_EXEC_TIMEOUT)
        ready_seconds = round(time.monotonic() - started, 2)
        secret = link_secret(link)
        split = urlsplit(link)
        base = f"{split.scheme}://{split.netloc}"
        state = v1.api(base, secret, "/api/state")
        if not state.get("project_path"):
            raise AssertionError("the first launch opened no project")
        if f"url={base}/" not in page.read_text(encoding="utf-8"):
            raise AssertionError("the preparing page did not switch to the service once it was ready")
        shutdown = close_through_window(launcher.pid, app, base, secret)
        launcher.wait(timeout=30)
        if launcher.returncode != 0:
            raise AssertionError(f"launcher exited with {launcher.returncode}")
    except Exception as error:
        if secret:
            raise AssertionError(str(error).replace(secret, "[redacted]")) from None
        raise
    finally:
        if launcher.poll() is None:
            launcher.terminate()
            try:
                launcher.wait(timeout=15)
            except subprocess.TimeoutExpired:
                launcher.kill()
                launcher.wait(timeout=5)
    service_seconds = round(ready_seconds - window_seconds, 2)
    # A second, argument-check-only run shows the cached Gatekeeper verdict.
    probe_started = time.monotonic()
    probe = subprocess.run(
        [str(app / "Contents" / "MacOS" / "Seeknal Studio"), "--port", "70000"],
        cwd=home, env=environment, capture_output=True, text=True, timeout=FIRST_EXEC_TIMEOUT,
    )
    if probe.returncode != 2 or "--port must be between 0 and 65535" not in probe.stderr:
        raise AssertionError(f"cached execution did not reach launch.py: exit {probe.returncode}: {probe.stderr[-800:]}")
    first = {
        "seconds_to_preparing_window": window_seconds,
        "seconds_to_ready": ready_seconds,
        "service_start_after_window_seconds": service_seconds,
        "cached_second_execution_seconds": round(time.monotonic() - probe_started, 2),
        "gatekeeper_scans": gatekeeper_scans(since, bundle_id),
        "startup_limit_seconds": STARTUP_LIMIT,
        "preparing_page": True,
        "shutdown": shutdown,
    }
    if service_seconds > STARTUP_LIMIT:
        raise AssertionError(f"the service took {service_seconds} s, over the {STARTUP_LIMIT} s start-up limit")
    return first


def app_processes(app: Path) -> dict[int, str]:
    """Every process on the machine running this app's code, owned by this run or not."""
    studio = spellings(app / "Contents")
    return {pid: command for pid, (_, command) in v1.process_rows().items() if any(path in command for path in studio)}


def close_while_preparing(app: Path, workspace: Path) -> dict[str, Any]:
    """Close the window the moment it appears, while the service is still starting.

    The service is ready within about a second once Gatekeeper's verdict is
    cached, so the window is closed as soon as it exists rather than after
    sampling the service; the service may still be importing or not yet
    spawned. Afterwards no process may run this app's code at all.
    """
    home, environment = launch_environment(workspace)
    if app_processes(app):
        raise AssertionError("processes from this app were already running before the step")
    launcher = subprocess.Popen(
        [str(app / "Contents" / "MacOS" / "Seeknal Studio")],
        cwd=home, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    output = Output(launcher)
    try:
        window, page = wait_for_window(launcher, app, FIRST_EXEC_TIMEOUT)
        preparing = 'data-state="preparing"' in page.read_text(encoding="utf-8")
        os.kill(window, signal.SIGTERM)
        owned = v1.descendants(launcher.pid)
        before = output.read()
        if "Access link file:" in before or not preparing:
            raise AssertionError("the service was already ready; the window was not closed while preparing")
        launcher.wait(timeout=30)
        if launcher.returncode != 0:
            raise AssertionError(f"launcher exited with {launcher.returncode} after the window closed while preparing")
        if not v1.wait_processes_gone(set(owned), timeout=30):
            raise AssertionError("app processes remained after the window closed while preparing")
        deadline = time.monotonic() + 30
        while app_processes(app) and time.monotonic() < deadline:
            time.sleep(0.2)
        leftover = app_processes(app)
        if leftover:
            raise AssertionError(f"processes from this app remained after the window closed while preparing: {sorted(leftover)}")
        text = before + output.read()
        if "Access link file:" in text:
            raise AssertionError("the service became ready after its window had closed")
        match = re.search(r"^Preparing Seeknal Studio: http://127\.0\.0\.1:(\d+)$", text, re.M)
        if match is None:
            raise AssertionError("the launcher did not report its port while preparing")
        try:
            socket.create_connection(("127.0.0.1", int(match.group(1))), timeout=2).close()
        except OSError:
            pass
        else:
            raise AssertionError("the Studio port still accepted connections after the window closed")
        return {
            "owned_at_close": len(owned),
            "service_spawned_at_close": any("/server.py" in command for command in owned.values()),
            "service_ready_at_close": False,
            "launcher_exit": 0,
            "app_processes_after_close": 0,
            "port_closed": True,
        }
    finally:
        if launcher.poll() is None:
            launcher.terminate()
            try:
                launcher.wait(timeout=15)
            except subprocess.TimeoutExpired:
                launcher.kill()
                launcher.wait(timeout=5)


def relocatable_run(app: Path, output_dir: Path) -> dict[str, Any]:
    """The relocatable acceptance on this exact app, without copying it first."""
    receipt_path = output_dir / "relocatable-runtime-receipt.json"
    result = subprocess.run(
        [
            sys.executable, str(ROOT / "tests" / "studio_relocatable_runtime_e2e.py"),
            "--app", str(app), "--in-place", "--output-dir", str(output_dir), "--receipt", str(receipt_path),
        ],
        env=relocatable.build_environment(), capture_output=True, text=True, timeout=3600,
    )
    (output_dir.parent / f"{output_dir.name}.log").write_text(result.stdout + result.stderr)
    receipt = json.loads(receipt_path.read_text()) if receipt_path.is_file() else {}
    if result.returncode != 0 or not receipt.get("passed"):
        raise AssertionError(
            f"relocatable acceptance failed on {app} (exit {result.returncode}): "
            f"{receipt.get('error') or result.stderr[-1500:]}"
        )
    return {
        "receipt": str(receipt_path),
        "passed": True,
        "app": receipt["relocated_app"],
        "digests": receipt["digests"],
        "processes": receipt["processes"],
        "tamper": receipt["tamper"],
        "jit": receipt["jit"],
    }


def owned_window(root_pid: int, app: Path) -> tuple[dict[int, str], int]:
    webframe = spellings(app / "Contents" / "Resources" / "studio" / "bin" / "webframe")
    owned = v1.descendants(root_pid)
    windows = [
        pid for pid, command in owned.items()
        if any(path in command for path in webframe) and " -w " in command
    ]
    if len(windows) != 1:
        raise AssertionError(f"expected one owned Webframe window, found {len(windows)}")
    return owned, windows[0]


def close_through_window(root_pid: int, app: Path, base: str, secret: str) -> dict[str, Any]:
    owned, window = owned_window(root_pid, app)
    os.kill(window, signal.SIGTERM)
    if not v1.wait_processes_gone({root_pid, *owned}, timeout=30):
        raise AssertionError("app processes remained after the Webframe window closed")
    try:
        v1.api(base, secret, "/api/state")
    except (URLError, OSError):
        pass
    else:
        raise AssertionError("backend remained reachable after the Webframe window closed")
    return {"owned_at_close": len(owned), "all_owned_processes_stopped": True}


def default_demo_launch(app: Path, workspace: Path, remembered: Path | None) -> dict[str, Any]:
    """Launch without --project: the demo must be the user's copy, never the bundle's."""
    home = workspace / "home"
    home.mkdir(parents=True, mode=0o700)
    environment = v1.sanitized_environment(home)
    environment.update(PATH=relocatable.DESKTOP_PATH, UV_OFFLINE="1")
    if remembered is not None:
        projects = Path(environment["SEEKNAL_STUDIO_PROJECTS_FILE"])
        projects.write_text(json.dumps({"last": str(remembered), "recent": [str(remembered)]}) + "\n")
        projects.chmod(0o600)
    expected = home / "Library" / "Application Support" / "Seeknal Studio" / "Demo"
    launcher = subprocess.Popen(
        [str(app / "Contents" / "MacOS" / "Seeknal Studio")],
        cwd=home, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    secret = ""
    try:
        link = v1.read_link(launcher, timeout=90)
        secret = link_secret(link)
        split = urlsplit(link)
        base = f"{split.scheme}://{split.netloc}"
        state = v1.api(base, secret, "/api/state")
        if state.get("project_path") != str(expected.resolve()):
            raise AssertionError(
                f"default launch opened {state.get('project_path')}, expected the user demo {expected}"
            )
        demo_files = sorted(
            path.relative_to(expected).as_posix() for path in expected.rglob("*") if path.is_file()
        )
        missing = sorted(set(build_app.DEMO_FILES) - set(demo_files))
        if missing:
            raise AssertionError(f"user demo is missing {missing}")
        shutdown = close_through_window(launcher.pid, app, base, secret)
        launcher.wait(timeout=30)
        if launcher.returncode != 0:
            raise AssertionError(f"launcher exited with {launcher.returncode}")
        return {
            "remembered_project": str(remembered) if remembered else None,
            "project_path": state["project_path"],
            "user_demo_files": len(demo_files),
            "shutdown": shutdown,
        }
    except Exception as error:
        if secret:
            raise AssertionError(str(error).replace(secret, "[redacted]")) from None
        raise
    finally:
        if launcher.poll() is None:
            launcher.terminate()
            try:
                launcher.wait(timeout=15)
            except subprocess.TimeoutExpired:
                launcher.kill()
                launcher.wait(timeout=5)


def gatekeeper_assessment(app: Path) -> dict[str, Any]:
    stamp = f"0083;{int(time.time()):08x};Safari;"
    # The system xattr: a Python "xattr" package earlier on PATH has no -r.
    subprocess.run([XATTR, "-w", "-r", "com.apple.quarantine", stamp, str(app)], check=True, timeout=600)
    quarantine = tool([XATTR, "-p", "com.apple.quarantine", str(app)])["stdout"]
    if quarantine != stamp:
        raise AssertionError(f"quarantine attribute not set on the copy: {quarantine!r}")
    distribution = tool(["syspolicy_check", "distribution", str(app), "--json"])
    try:
        distribution["json"] = json.loads(distribution["stdout"])
    except ValueError:
        distribution["json"] = None
    spctl = tool(["spctl", "-a", "-vv", "-t", "exec", str(app)])
    text = " ".join(part[key] for part in (distribution, spctl) for key in ("stdout", "stderr")).lower()
    damaged = [marker for marker in DAMAGED_MARKERS if marker in text]
    # Recorded, not required to pass: an unsigned app is expected to be rejected
    # as unverified. A broken-seal verdict would mean the image damaged the app.
    if damaged:
        raise AssertionError(f"Gatekeeper reports a damaged app, not an unverified one: {damaged}")
    return {
        "quarantine": quarantine,
        "syspolicy_check_distribution": distribution,
        "spctl": spctl,
        "accepted": spctl["exit_code"] == 0,
        "damaged_markers": damaged,
    }


def launch_process(app: Path) -> tuple[int, str] | None:
    launch = spellings(app / "Contents" / "Resources" / "studio" / "launch.py")
    for pid, (_, command) in v1.process_rows().items():
        if any(path in command for path in launch):
            return pid, command
    return None


def lsappinfo_entries(app: Path) -> list[str]:
    output = tool(["lsappinfo", "list"], timeout=60)["stdout"]
    blocks = re.split(r"\n(?=\s*\d+\) )", output)
    needles = ("Seeknal", "webframe", *spellings(app))
    return [block.strip()[:1500] for block in blocks if any(needle in block for needle in needles)]


def launchservices_launch(app: Path, workspace: Path) -> dict[str, Any]:
    # A LaunchServices launch is a GUI app launch: launchd's xpcproxy may not
    # create its output files on an external volume (the sandbox denies
    # file-write-create and open fails with -10810), and the app's own first
    # write there waits on a privacy (removable volume) prompt. Its HOME,
    # project and output therefore live in a private directory on the
    # system volume; the output is copied into the workspace afterwards.
    workspace.mkdir(parents=True, exist_ok=True)
    logs = Path(tempfile.mkdtemp(prefix="seeknal-dmg-ls-"))
    home = logs / "home"
    home.mkdir(mode=0o700)
    project = v1.copy_demo(logs)
    stdout = logs / "stdout.log"
    stderr = logs / "stderr.log"
    environment = {
        "HOME": str(home),
        "SEEKNAL_STUDIO_PROJECTS_FILE": trust_beforehand(home / "projects.json", project),
        "PYTHONUNBUFFERED": "1",
    }
    command = ["open", "-n"]
    for key, value in environment.items():
        command += ["--env", f"{key}={value}"]
    command += ["--stdout", str(stdout), "--stderr", str(stderr), str(app), "--args", "--project", str(project)]
    opened = tool(command, timeout=60)
    if opened["exit_code"] != 0:
        raise AssertionError(f"open -n failed: {opened['stderr']}")
    secret = ""
    process: tuple[int, str] | None = None
    try:
        deadline = time.monotonic() + 90
        link = None
        while link is None and time.monotonic() < deadline:
            link = read_access_link(stdout.read_text(errors="replace")) if stdout.is_file() else None
            if link is None:
                time.sleep(0.5)
        if link is None:
            raise AssertionError(f"LaunchServices launch published no access link: {stderr.read_text()[-800:] if stderr.is_file() else ''}")
        secret = link_secret(link)
        split = urlsplit(link)
        base = f"{split.scheme}://{split.netloc}"
        state = v1.api(base, secret, "/api/state")
        if state.get("project_path") != str(project.resolve()):
            raise AssertionError(f"LaunchServices launch opened {state.get('project_path')}")
        process = launch_process(app)
        if process is None:
            raise AssertionError("no launch.py process from the launched app")
        if "-psn_" in process[1]:
            raise AssertionError(f"launch.py received a process serial number argument: {process[1]}")
        apps = lsappinfo_entries(app)
        shutdown = close_through_window(process[0], app, base, secret)
        return {
            "open": opened,
            "environment": sorted(environment),
            "project_path": state["project_path"],
            "launch_argv": process[1].replace(str(app), "<app>"),
            "psn_argument": False,
            "lsappinfo": apps,
            "shutdown": shutdown,
        }
    except Exception as error:
        if secret:
            raise AssertionError(str(error).replace(secret, "[redacted]")) from None
        raise
    finally:
        if process is None:
            process = launch_process(app)
        if process is not None and v1.process_exists(process[0]):
            os.kill(process[0], signal.SIGTERM)
        for log in (stdout, stderr):
            if log.is_file():
                shutil.copyfile(log, workspace / log.name)
        shutil.rmtree(logs, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output_dir = relocatable.safe_output(
        Path(args.output_dir) if args.output_dir else Path(tempfile.mkdtemp(prefix="seeknal-dmg-")),
        "output directory",
    )
    receipt_path = relocatable.safe_output(
        Path(args.receipt) if args.receipt else output_dir / "dmg-receipt.json", "receipt"
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema_version": 1,
        "passed": False,
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()),
        "output_dir": str(output_dir),
    }
    # A private temporary directory, as in build_dmg.py: an external volume refuses mountpoints.
    mountpoint = Path(tempfile.mkdtemp(prefix="seeknal-dmg-e2e-")) / "mnt"
    attached = False
    try:
        started = time.monotonic()
        built = build_app.output_path(args.app) if args.app else build(output_dir, args.uv_cache)
        built_digest = v1.tree_digest(built)
        receipt["build"] = {
            "app": str(built),
            "supplied": bool(args.app),
            "seconds": round(time.monotonic() - started, 1),
            "tree_sha256": built_digest,
        }

        command = [
            sys.executable, str(ROOT / "build_dmg.py"), "--app", str(built),
            "--output-dir", str(output_dir / "installers"),
        ]
        if args.allow_dirty:
            command.append("--allow-dirty")
        started = time.monotonic()
        result = subprocess.run(command, env=relocatable.build_environment(), capture_output=True, text=True, timeout=3600)
        (output_dir / "build_dmg.log").write_text(result.stdout + result.stderr)
        if result.returncode != 0:
            raise AssertionError(f"build_dmg.py failed with exit {result.returncode}: {result.stderr[-1500:]}")
        images = sorted((output_dir / "installers").glob("*.dmg"))
        if len(images) != 1:
            raise AssertionError(f"expected one image, found {[path.name for path in images]}")
        dmg = images[0]
        manifest = json.loads(dmg.with_name(dmg.name + ".manifest.json").read_text())
        checksum = dmg.with_name(dmg.name + ".sha256").read_text().split()
        if checksum != [build_app.sha256(dmg), dmg.name] or manifest["dmg"]["sha256"] != checksum[0]:
            raise AssertionError("image checksum file or manifest does not match the image")
        if manifest["app"]["tree_sha256"] != built_digest:
            raise AssertionError("image manifest records another app tree")
        receipt["dmg"] = {
            "path": str(dmg),
            "seconds": round(time.monotonic() - started, 1),
            "manifest": manifest,
        }

        image_info = plistlib.loads(subprocess.run(
            ["hdiutil", "imageinfo", "-plist", str(dmg)], check=True, capture_output=True, timeout=120
        ).stdout)
        if image_info.get("Format") != "ULFO":
            raise AssertionError(f"image format is {image_info.get('Format')}, not ULFO")
        receipt["dmg"]["imageinfo_format"] = image_info["Format"]

        mountpoint.mkdir()
        subprocess.run(
            ["hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", str(mountpoint), str(dmg)],
            check=True, capture_output=True, timeout=600,
        )
        attached = True
        entries = sorted(os.listdir(mountpoint))
        if entries != ["Applications", APP_NAME] or os.readlink(mountpoint / "Applications") != "/Applications":
            raise AssertionError(f"image volume holds {entries}")
        if not os.statvfs(mountpoint).f_flag & os.ST_RDONLY:
            raise AssertionError("image is not mounted read-only")
        mounted = mountpoint / APP_NAME
        mounted_digest = v1.tree_digest(mounted)
        if mounted_digest != built_digest:
            raise AssertionError("the app on the image differs from the built app")
        verify = tool(["codesign", "--verify", "--strict", "--deep", "--verbose=2", str(mounted)])
        if verify["exit_code"] != 0 and not args.allow_unsigned_app:
            raise AssertionError(f"codesign --verify failed on the mounted app: {verify['stderr'][-800:]}")
        receipt["mounted"] = {
            "entries": entries,
            "read_only": True,
            "tree_sha256": mounted_digest,
            "codesign_verify": verify,
        }

        runs = output_dir / "runs"
        runs.mkdir()
        receipt["first_execution"] = {"read_only_image": first_execution(mounted, output_dir / "first-exec-image")}
        receipt["close_while_preparing"] = close_while_preparing(mounted, output_dir / "close-preparing")
        receipt["read_only_image_run"] = relocatable_run(mounted, runs / "read-only-image")
        bundle_demo = mounted / "Contents" / "Resources" / "studio" / "demo"
        receipt["default_demo"] = {
            "first_launch": default_demo_launch(mounted, output_dir / "demo-first", None),
            "remembered_bundle_demo": default_demo_launch(mounted, output_dir / "demo-remembered", bundle_demo),
        }

        installed = output_dir / "Applications" / APP_NAME
        installed.parent.mkdir()
        subprocess.run(["ditto", str(mounted), str(installed)], check=True, timeout=600)
        if v1.tree_digest(installed) != built_digest:
            raise AssertionError("the copy from the image differs from the built app")
        # Same code identity as the image, so this records the cached verdict on this machine.
        receipt["first_execution"]["applications_copy"] = first_execution(installed, output_dir / "first-exec-copy")
        receipt["applications_copy_run"] = relocatable_run(installed, runs / "applications-copy")

        quarantined = output_dir / "quarantined" / APP_NAME
        quarantined.parent.mkdir()
        subprocess.run(["ditto", str(mounted), str(quarantined)], check=True, timeout=600)
        receipt["gatekeeper"] = gatekeeper_assessment(quarantined)

        receipt["launchservices"] = launchservices_launch(installed, output_dir / "launchservices")
        if v1.tree_digest(installed) != built_digest:
            raise AssertionError("the installed copy changed during the LaunchServices session")
        receipt["passed"] = True
    except BaseException as error:
        receipt["error"] = str(error)[:1500]
        raise
    finally:
        if attached:
            detached = tool(["hdiutil", "detach", str(mountpoint)], timeout=120)
            if detached["exit_code"] != 0:
                time.sleep(2)
                detached = tool(["hdiutil", "detach", "-force", str(mountpoint)], timeout=120)
            receipt["detach"] = {"exit_code": detached["exit_code"], "stderr": detached["stderr"]}
            if detached["exit_code"] != 0:
                receipt["passed"] = False
                relocatable.warn(f"ERROR: the image is still attached at {mountpoint}")
        receipt["mountpoint"] = str(mountpoint)
        for directory in (mountpoint, mountpoint.parent):
            try:
                directory.rmdir()  # fails, and so keeps it, while anything is still mounted there
            except OSError:
                pass
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        print(f"Receipt: {receipt_path}")
    print(
        "Seeknal Studio disk image: ULFO image with the app and an /Applications link; the app ran "
        "in place from the read-only image and from a copy, opened the user demo by default, was "
        "assessed by Gatekeeper as a quarantined copy, and launched through LaunchServices."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
