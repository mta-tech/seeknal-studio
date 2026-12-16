#!/usr/bin/env python3
"""Build and exercise the actual host-bound Seeknal Studio v1 app artifact."""

from __future__ import annotations

import csv
from email.parser import HeaderParser
import hashlib
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_app  # noqa: E402
from local_access import (  # noqa: E402
    TOKEN_HEADER,
    WINDOW_ENV,
    link_secret,
    read_access_link,
)
from trusted_server import trust_beforehand  # noqa: E402


EVIDENCE = ROOT / "evidence" / "studio-v1"
MARKER = "v1 package acceptance"
TERMINAL = {"succeeded", "success", "failed", "cancelled", "canceled", "timeout"}
# The system ps: a "ps" earlier on PATH must not decide whether a process stopped.
PS = "/bin/ps"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_identity() -> dict[str, dict[str, str]]:
    return {
        "sources": {name: sha256(ROOT / name) for name in build_app.SOURCE_FILES},
        "demo_sources": {
            name: sha256(ROOT / "demo" / name) for name in build_app.DEMO_FILES
        },
    }


def identity_digest(identity: dict[str, dict[str, str]]) -> str:
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode() + b"\0" + sha256(path).encode() + b"\n")
    return digest.hexdigest()


def sanitized_environment(home: Path) -> dict[str, str]:
    allowed = (
        "PATH",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "__CF_USER_TEXT_ENCODING",
    )
    environment = {name: os.environ[name] for name in allowed if name in os.environ}
    environment.update(
        HOME=str(home),
        PYTHONUNBUFFERED="1",
        SEEKNAL_STUDIO_PROJECTS_FILE=str(home / "projects.json"),
    )
    return environment


def copy_demo(destination: Path) -> Path:
    project = destination / "project"
    for relative in build_app.DEMO_FILES:
        source = ROOT / "demo" / relative
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return project


def read_link(process: subprocess.Popen[str], timeout: float = 45) -> str:
    assert process.stdout is not None
    output = bytearray()
    deadline = time.monotonic() + timeout
    descriptor = process.stdout.fileno()
    os.set_blocking(descriptor, False)
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(
                    f"packaged launcher exited during startup with {process.returncode}"
                )
            events = selector.select(min(0.5, deadline - time.monotonic()))
            if not events:
                continue
            try:
                chunk = os.read(descriptor, 64 * 1024)
            except BlockingIOError:
                continue
            if not chunk:
                continue
            output.extend(chunk)
            link = read_access_link(bytes(output).decode(errors="replace"))
            if link:
                return link
    raise AssertionError("packaged launcher did not publish its private access-link file")


def api(base: str, secret: str, path: str) -> dict[str, Any]:
    request = Request(base + path, headers={TOKEN_HEADER: secret})
    with urlopen(request, timeout=10) as response:
        value = json.load(response)
    if not isinstance(value, dict):
        raise AssertionError(f"unexpected API reply for {path}")
    return value


def run_controls(environment: dict[str, str]) -> int:
    result = subprocess.run(
        [
            str(ROOT / ".runtime" / "venv" / "bin" / "python"),
            "-m",
            "unittest",
            "tests.test_release_package",
            "-v",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise AssertionError("release-package prerequisite controls failed")
    match = re.search(r"Ran (\d+) tests?", result.stderr + result.stdout)
    return int(match.group(1)) if match else 0


def expected_package_files() -> set[str]:
    files = {
        "Contents/Info.plist",
        "Contents/MacOS/Seeknal Studio",
        "Contents/_CodeSignature/CodeResources",
        "Contents/Resources/AppIcon.icns",
        "Contents/Resources/studio/.runtime/runtime-config.json",
        "Contents/Resources/studio/bin/webframe",
        "Contents/Resources/studio/source-manifest.json",
    }
    files.update(f"Contents/Resources/studio/{name}" for name in build_app.SOURCE_FILES)
    files.update(
        f"Contents/Resources/studio/demo/{name}" for name in build_app.DEMO_FILES
    )
    return files


def verify_runtime_tree(runtime_root: Path, lock: Path) -> dict[str, int]:
    """Check the bundled runtime's shape independently of the builder's manifest.

    runtime/ holds only python and tools; tools holds only uv and the seeknal
    shim; the installed distributions are exactly the lock's pins; and every
    site-packages file is owned by a distribution RECORD or is its bytecode.
    """
    entries = sorted(path.name for path in runtime_root.iterdir())
    if entries != ["python", "tools"]:
        raise AssertionError(f"unexpected runtime top-level entries: {entries}")
    tools = sorted(path.name for path in (runtime_root / "tools").iterdir())
    if tools != ["seeknal", "uv"] or not all(
        (runtime_root / "tools" / name).is_file() for name in tools
    ):
        raise AssertionError(f"runtime tools must be exactly uv and seeknal: {tools}")
    site = runtime_root / "python" / "lib" / "python3.11" / "site-packages"
    installed = set()
    owned: set[str] = set()
    for info in site.glob("*.dist-info"):
        headers = HeaderParser().parsestr((info / "METADATA").read_text(encoding="utf-8", errors="replace"))
        name = re.sub(r"[-_.]+", "-", headers.get("Name", "")).lower()
        installed.add(f"{name}=={headers.get('Version', '')}")
        for row in csv.reader((info / "RECORD").read_text(encoding="utf-8").splitlines()):
            if row:
                owned.add(os.path.normpath(site / row[0]))
    pins = set(build_app.locked_pins(lock))
    if installed != pins:
        raise AssertionError(
            f"installed distributions differ from the lock: extra={sorted(installed - pins)}, "
            f"missing={sorted(pins - installed)}"
        )
    # CPython ships site-packages/README.txt itself; nothing else may be unowned.
    unowned = [
        path.relative_to(site).as_posix()
        for path in site.rglob("*")
        if path.is_file()
        and str(path) not in owned
        and not (path.suffix == ".pyc" and path.parent.name == "__pycache__")
        and path != site / "README.txt"
    ]
    if unowned:
        raise AssertionError(f"site-packages files no distribution owns: {unowned[:10]}")
    return {"distributions": len(installed), "recorded_files": len(owned)}


def verify_package(candidate: Path, expected: dict[str, dict[str, str]]) -> dict[str, Any]:
    symlinks = [path.relative_to(candidate).as_posix() for path in candidate.rglob("*") if path.is_symlink()]
    if symlinks:
        raise AssertionError(f"candidate contains symlinks: {symlinks}")
    resources = candidate / "Contents" / "Resources" / "studio"
    manifest = json.loads((resources / "source-manifest.json").read_text())
    # The bundled runtime tree is too large to enumerate here; it is bound to
    # the file count and tree digest the builder recorded in the manifest.
    runtime_root = candidate / "Contents" / "Resources" / "runtime"
    runtime = manifest.get("runtime") or {}
    runtime_files = [path for path in runtime_root.rglob("*") if path.is_file()]
    if (
        runtime.get("kind") != "bundled"
        or len(runtime_files) != runtime.get("file_count")
        or tree_digest(runtime_root) != runtime.get("tree_sha256")
    ):
        raise AssertionError("candidate runtime tree does not match its manifest")
    verify_runtime_tree(runtime_root, resources / build_app.LOCK_NAME)
    actual_files = {
        path.relative_to(candidate).as_posix()
        for path in candidate.rglob("*")
        if path.is_file() and runtime_root not in path.parents
    }
    unexpected = actual_files - expected_package_files()
    missing = expected_package_files() - actual_files
    if unexpected or missing:
        raise AssertionError(
            f"candidate file set differs: unexpected={sorted(unexpected)}, missing={sorted(missing)}"
        )
    if manifest.get("sources") != expected["sources"]:
        raise AssertionError("candidate source manifest does not match current sources")
    if manifest.get("demo_sources") != expected["demo_sources"]:
        raise AssertionError("candidate demo manifest does not match current fixture")
    if manifest.get("studio_version") != build_app.VERSION:
        raise AssertionError("candidate version does not match build version")
    return manifest


def control_commands() -> list[str]:
    target = "seeknal/transforms/clean_orders.yml"
    marker = json.dumps(MARKER)
    encoded_target = json.dumps(target)
    return [
        "(async()=>{const token=globalThis.STUDIO_SESSION;if(typeof token!=='string')throw Error('private Webframe session unavailable');const nativeFetch=window.fetch.bind(window);const secured=(path)=>nativeFetch(path,{headers:{'X-Seeknal-Studio-Token':token}});const [html,css,script]=await Promise.all([secured('/index.html').then(r=>r.text()),secured('/styles.css').then(r=>r.text()),secured('/app.js').then(r=>r.text())]);const parsed=new DOMParser().parseFromString(html,'text/html');parsed.querySelectorAll('script,link[rel=stylesheet]').forEach(node=>node.remove());document.head.replaceWith(parsed.head);document.body.replaceWith(parsed.body);const style=document.createElement('style');style.textContent=css;document.head.append(style);window.fetch=(input,init={})=>{const headers=new Headers(init.headers||{});headers.set('X-Seeknal-Studio-Token',token);return nativeFetch(input,{...init,headers})};(0,eval)(script);return await new Promise((resolve,reject)=>{let n=0;const t=setInterval(()=>{const s=window.studio?.snapshot();if(s?.nodes===6&&s.selectedFile){clearInterval(t);resolve({nodes:s.nodes,edges:s.edges,file:s.selectedFile,configured:s.agentConfigured})}else if(n++>200){clearInterval(t);reject(Error('Studio readiness timeout'))}},100)})})()",
        f"(async()=>{{await studio.selectNode('transform.clean_orders');const e=document.querySelector('#code-editor');e.value=e.value.replace('Paid orders enriched with customer attributes','Paid orders enriched with customer attributes · '+{marker});e.dispatchEvent(new Event('input',{{bubbles:true}}));const value={{file:studio.snapshot().selectedFile,dirty:studio.snapshot().dirty,flow:studio.state.editorFlow.phase}};if(!value.dirty)throw Error('editor did not become dirty: '+JSON.stringify(value));return value}})()",
        "(()=>{const b=document.querySelector('#validate-draft');const disabled=b.disabled;if(disabled)throw Error('validate button disabled: '+JSON.stringify({flow:studio.state.editorFlow.phase,dirty:studio.snapshot().dirty,job:studio.state.activeJob?.status}));b.click();return {clicked:true,disabled:false}})()",
        f"new Promise((resolve,reject)=>{{let n=0;const t=setInterval(()=>{{const j=studio.state.activeJob;const f=studio.state.editorFlow;if(j?.action==='validate-draft'&&['succeeded','failed','cancelled'].includes(j.status)&&['passed','failed'].includes(f.phase)){{clearInterval(t);fetch('/api/file?path='+encodeURIComponent({encoded_target})).then(r=>r.json()).then(file=>resolve({{status:j.status,exit:j.exit_code,flow:f.phase,activeUnchanged:!file.content.includes({marker}),approval:Boolean(f.approval)}}))}}else if(n++>600){{clearInterval(t);reject(Error('draft validation timeout'))}}}},100)}})",
        "(()=>{const b=document.querySelector('#apply-draft');const disabled=b.disabled;if(disabled)throw Error('apply button disabled: '+JSON.stringify({flow:studio.state.editorFlow.phase,dirty:studio.snapshot().dirty,job:studio.state.activeJob?.status}));b.click();return {clicked:true,disabled:false}})()",
        f"new Promise((resolve,reject)=>{{let n=0;const t=setInterval(()=>{{const j=studio.state.activeJob;if(j?.action==='apply-draft'&&['succeeded','failed','cancelled'].includes(j.status)&&!studio.state.pendingDraftApply){{clearInterval(t);fetch('/api/file?path='+encodeURIComponent({encoded_target})).then(r=>r.json()).then(file=>resolve({{status:j.status,exit:j.exit_code,activeChanged:file.content.includes({marker}),dirty:studio.snapshot().dirty}}))}}else if(n++>600){{clearInterval(t);reject(Error('draft apply timeout'))}}}},100)}})",
        "(()=>{const b=document.querySelector('#run-button');const disabled=b.disabled;if(disabled)throw Error('run button disabled: '+JSON.stringify({dirty:studio.snapshot().dirty,job:studio.state.activeJob?.status}));b.click();return {clicked:true,disabled:false}})()",
        "new Promise((resolve,reject)=>{let n=0;const t=setInterval(()=>{const j=studio.state.activeJob;const node=studio.state.graph.nodes.find(x=>x.id==='transform.customer_ltv');if(j?.action==='run'&&['succeeded','failed','cancelled'].includes(j.status)&&Number.isFinite(node?.row_count)){clearInterval(t);resolve({status:j.status,exit:j.exit_code,rowCount:node.row_count,logLines:(j.logs||'').split('\\n').filter(Boolean).length})}else if(n++>1200){clearInterval(t);reject(Error('pipeline run timeout'))}},100)})",
        "fetch('/api/preview?node=transform.customer_ltv').then(async r=>{const p=await r.json();const columns=Array.isArray(p.columns)?p.columns:[];const rows=(p.rows||[]).map(row=>Array.isArray(row)?Object.fromEntries(columns.map((column,index)=>[column,row[index]])):row);return {http:r.status,rowCount:p.row_count,fresh:p.fresh,columns,rows}})",
    ]


def run_native_control(
    webframe: Path,
    base: str,
    secret: str,
    environment: dict[str, str],
) -> list[dict[str, Any]]:
    control_environment = dict(environment)
    control_environment[WINDOW_ENV] = secret
    result = subprocess.run(
        [str(webframe), "-c", base + "/index.html"],
        input="\n".join(control_commands()) + "\n",
        cwd=Path(environment["HOME"]),
        env=control_environment,
        capture_output=True,
        text=True,
        timeout=240,
    )
    if result.returncode != 0:
        detail = result.stderr.replace(secret, "[redacted]")[-1000:]
        raise AssertionError(f"native Webframe control failed: {detail}")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != len(control_commands()):
        raise AssertionError(
            f"native Webframe returned {len(lines)} results; expected {len(control_commands())}"
        )
    values = [json.loads(line) for line in lines]
    if not all(isinstance(value, dict) for value in values):
        raise AssertionError("native Webframe returned a non-object result")
    return values


def process_rows() -> dict[int, tuple[int, str]]:
    output = subprocess.check_output(
        [PS, "-axo", "pid=,ppid=,command="], text=True
    )
    rows: dict[int, tuple[int, str]] = {}
    for line in output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        rows[int(parts[0])] = (int(parts[1]), parts[2])
    return rows


def descendants(root_pid: int) -> dict[int, str]:
    rows = process_rows()
    selected: dict[int, str] = {}
    frontier = {root_pid}
    while frontier:
        parents = frontier
        frontier = set()
        for pid, (parent, command) in rows.items():
            if parent in parents and pid not in selected:
                selected[pid] = command
                frontier.add(pid)
    return selected


def process_exists(pid: int) -> bool:
    """Whether *pid* still runs; an exited child its parent has not reaped is not running."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # kill(pid, 0) also succeeds for a zombie: a harness that started the
    # launcher itself reaps it only after checking that everything stopped.
    # Only ps's own "no such process" (exit 1, no row) or a zombie row counts as
    # gone; any other ps failure is not evidence that the process stopped.
    try:
        completed = subprocess.run(
            [PS, "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"cannot check process {pid} with {PS}: {error}") from error
    state = completed.stdout.strip()
    if completed.returncode == 1 and not state:
        return False
    if completed.returncode != 0 or not state:
        raise RuntimeError(
            f"cannot check process {pid}: {PS} exited {completed.returncode}: {completed.stderr.strip()[-300:]}"
        )
    return not state.startswith("Z")


def wait_processes_gone(pids: set[int], timeout: float = 15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(process_exists(pid) for pid in pids):
            return True
        time.sleep(0.1)
    return not any(process_exists(pid) for pid in pids)


def assert_ui_results(values: list[dict[str, Any]]) -> None:
    if values[0] != {
        "nodes": 6,
        "edges": 5,
        "file": "seeknal/transforms/customer_ltv.yml",
        "configured": False,
    }:
        raise AssertionError(f"unexpected initial UI state: {values[0]}")
    if values[1].get("dirty") is not True or values[1].get("flow") != "dirty":
        raise AssertionError(f"editor did not become dirty: {values[1]}")
    if values[3] != {
        "status": "succeeded",
        "exit": 0,
        "flow": "passed",
        "activeUnchanged": True,
        "approval": True,
    }:
        raise AssertionError(f"draft validation contract failed: {values[3]}")
    if values[5] != {
        "status": "succeeded",
        "exit": 0,
        "activeChanged": True,
        "dirty": False,
    }:
        raise AssertionError(f"draft apply contract failed: {values[5]}")
    if values[7].get("status") != "succeeded" or values[7].get("exit") != 0:
        raise AssertionError(f"explicit run failed: {values[7]}")
    if values[7].get("rowCount") != 3 or values[7].get("logLines", 0) < 1:
        raise AssertionError(f"run output/log evidence is incomplete: {values[7]}")
    preview = values[8]
    if preview.get("http") != 200 or preview.get("rowCount") != 3 or preview.get("fresh") is not True:
        raise AssertionError(f"fresh preview failed: {preview}")
    required = {"customer_id", "customer_name", "segment", "lifetime_value", "orders"}
    if not required.issubset(set(preview.get("columns") or [])):
        raise AssertionError(f"preview schema is incomplete: {preview}")
    def exact_integer(value: Any) -> int:
        number = Decimal(str(value))
        if not number.is_finite() or number != number.to_integral_value():
            raise AssertionError(f"fixture value is not an exact integer: {value!r}")
        return int(number)

    actual = {
        row["customer_id"]: {
            "customer_name": row["customer_name"],
            "segment": row["segment"],
            "lifetime_value": exact_integer(row["lifetime_value"]),
            "orders": exact_integer(row["orders"]),
        }
        for row in preview.get("rows") or []
    }
    expected = {
        "C001": {
            "customer_name": "Ayu",
            "segment": "Retail",
            "lifetime_value": 340000,
            "orders": 2,
        },
        "C002": {
            "customer_name": "Bima",
            "segment": "SMB",
            "lifetime_value": 1215000,
            "orders": 2,
        },
        "C003": {
            "customer_name": "Citra",
            "segment": "Enterprise",
            "lifetime_value": 2320000,
            "orders": 1,
        },
    }
    if actual != expected:
        raise AssertionError(
            "preview values do not match the paid-order authority fixture "
            f"(including pending-order exclusion): {actual}"
        )


def main() -> int:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema_version": 1,
        "passed": False,
        "isolation": {
            "home": "temporary",
            "project": "source-only synthetic copy",
            "registry": "temporary private file",
            "os_account": "same as builder",
            "separate_os_user": False,
        },
        "provider_requests": 0,
    }
    secret = ""
    launcher: subprocess.Popen[str] | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="seeknal-studio-v1-package-") as name:
            workspace = Path(name)
            home = workspace / "home"
            outside = workspace / "outside-source"
            home.mkdir(mode=0o700)
            outside.mkdir()
            environment = sanitized_environment(home)
            receipt["prerequisite_control_tests"] = run_controls(environment)
            project = copy_demo(workspace)
            candidate = workspace / "artifact" / "Seeknal Studio-v1.0.1.app"
            initial_identity = source_identity()
            # The sanitized HOME hides the builder's uv and its managed CPython,
            # so both inputs are located with the real environment first.
            uv = build_app.find_uv()
            if uv is None:
                raise AssertionError("uv is required to build the bundled runtime")
            python_build = build_app.default_python_build(Path(uv))
            build = subprocess.run(
                [
                    sys.executable, str(ROOT / "build_app.py"), "--output", str(candidate),
                    "--uv", uv, "--python-build", str(python_build),
                ],
                cwd=outside,
                env=environment,
                capture_output=True,
                text=True,
                timeout=1800,
            )
            if build.returncode != 0:
                raise AssertionError(f"v1 artifact build failed with exit {build.returncode}")
            manifest = verify_package(candidate, initial_identity)
            artifact_before = tree_digest(candidate)
            receipt.update(
                studio_version=manifest["studio_version"],
                git_head=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                source_identity_sha256=identity_digest(initial_identity),
                artifact_tree_sha256=artifact_before,
                packaged_file_count=len(expected_package_files()),
                manifest_verified=True,
            )

            trust_beforehand(Path(environment["SEEKNAL_STUDIO_PROJECTS_FILE"]), project)
            executable = candidate / "Contents" / "MacOS" / "Seeknal Studio"
            launcher = subprocess.Popen(
                [str(executable), "--project", str(project)],
                cwd=outside,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            link = read_link(launcher)
            secret = link_secret(link)
            split = urlsplit(link)
            base = f"{split.scheme}://{split.netloc}"
            state = api(base, secret, "/api/state")
            if state.get("project_path") != str(project.resolve()):
                raise AssertionError("packaged app opened a project other than the synthetic copy")
            if state.get("seeknal_version") != "2.14.0":
                raise AssertionError("packaged app did not publish Seeknal 2.14.0")

            webframe = candidate / "Contents" / "Resources" / "studio" / "bin" / "webframe"
            ui_results = run_native_control(webframe, base, secret, environment)
            assert_ui_results(ui_results)
            receipt["native_ui"] = {
                "nodes": ui_results[0]["nodes"],
                "edges": ui_results[0]["edges"],
                "agent_configured": ui_results[0]["configured"],
                "edit_dirty": ui_results[1]["dirty"],
                "draft_validation": ui_results[3],
                "draft_apply": ui_results[5],
                "explicit_run": ui_results[7],
                "preview": ui_results[8],
            }

            owned = descendants(launcher.pid)
            windows = {
                pid for pid, command in owned.items()
                if str(webframe) in command and " -w " in command
            }
            servers = {pid for pid, command in owned.items() if command.endswith("/server.py") or "/server.py " in command}
            workers = {
                pid for pid, command in owned.items()
                if "engine_bridge.py lint-worker" in command
            }
            if len(windows) != 1 or len(servers) != 1 or len(workers) < 1:
                raise AssertionError(
                    f"owned process topology incomplete: windows={len(windows)}, "
                    f"servers={len(servers)}, workers={len(workers)}"
                )
            captured = set(owned)
            os.kill(next(iter(windows)), signal.SIGTERM)
            launcher.wait(timeout=20)
            if launcher.returncode != 0:
                raise AssertionError(f"launcher exited with {launcher.returncode}")
            if not wait_processes_gone(captured):
                raise AssertionError("owned app processes remained after native window close")
            try:
                api(base, secret, "/api/state")
            except (URLError, OSError):
                backend_stopped = True
            else:
                backend_stopped = False
            if not backend_stopped:
                raise AssertionError("packaged backend remained reachable after window close")
            receipt["shutdown"] = {
                "native_window_closed": True,
                "launcher_exit": launcher.returncode,
                "backend_stopped": True,
                "captured_server_count": len(servers),
                "captured_worker_count": len(workers),
                "all_owned_processes_stopped": True,
            }

            if tree_digest(candidate) != artifact_before:
                raise AssertionError("the packaged app changed during native acceptance")
            if source_identity() != initial_identity:
                raise AssertionError("product sources changed during package acceptance")
            receipt["source_stable_through_acceptance"] = True
            receipt["passed"] = True
            (EVIDENCE / "package-manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n"
            )
    except BaseException as error:
        if secret:
            message = str(error).replace(secret, "[redacted]")
        else:
            message = str(error)
        receipt["error"] = message[:1000]
        raise
    finally:
        if launcher is not None and launcher.poll() is None:
            launcher.terminate()
            try:
                launcher.wait(timeout=15)
            except subprocess.TimeoutExpired:
                launcher.kill()
                launcher.wait(timeout=5)
        (EVIDENCE / "package-receipt.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n"
        )
    print(
        "Seeknal Studio v1 package: manifest-bound artifact, native edit/draft/apply/run/preview, "
        "and owned shutdown verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
