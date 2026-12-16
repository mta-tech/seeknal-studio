#!/usr/bin/env python3
"""Live, provider-free Studio v1 SSH acceptance on one owned remote fixture.

This executable harness is intentionally excluded from unittest discovery.  It
creates a random mode-0700 project below remote ``/tmp``, starts one private
local launcher/registry, and records only synthetic values and owned PIDs.  It
never targets the historical remote demo, scans unrelated command lines, or
removes shared/versioned Studio caches.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
from decimal import Decimal
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from build_app import DEMO_FILES  # noqa: E402
from local_access import TOKEN_HEADER, link_secret, read_access_link  # noqa: E402
from remote_workspace import SERVER_FILES, server_bundle, validate_host  # noqa: E402
from trusted_server import trust_beforehand  # noqa: E402


# The SSH host (user@host or an ~/.ssh/config alias) must be given explicitly.
HOST = os.environ.get("SEEKNAL_STUDIO_V1_SSH_HOST", "").strip()
PYTHON = ROOT / ".runtime" / "venv" / "bin" / "python"
EVIDENCE = ROOT / "evidence" / "studio-v1"
RECEIPT = EVIDENCE / "ssh-e2e.json"
LAUNCHER_LOG = EVIDENCE / "ssh-launcher.log"
SESSION = f"studio-v1-ssh-{os.getpid()}"
TERMINAL = {"succeeded", "failed", "cancelled"}
TRANSFORM = "seeknal/transforms/clean_orders.yml"
BASE = ""
ACCESS: dict[str, str] = {}
BROWSER_ENV: dict[str, str] | None = None


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def redact(value: str) -> str:
    for secret in ACCESS.values():
        value = value.replace(secret, "[REDACTED]")
    return value


def assert_that(condition: Any, message: str, evidence: Any = None) -> None:
    if not condition:
        raise AssertionError(f"{message}: {evidence!r}")


def record(receipt: dict[str, Any], name: str, evidence: Any) -> None:
    receipt["checks"].append({"name": name, "passed": True, "evidence": evidence})
    print(f"PASS {name}", flush=True)


def blocker(receipt: dict[str, Any], name: str, evidence: Any) -> None:
    item = {"name": name, "passed": False, "evidence": evidence}
    receipt["checks"].append(item)
    receipt["blockers"].append(item)


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def wait_for(
    getter: Callable[[], Any],
    predicate: Callable[[Any], bool],
    *,
    timeout: float,
    label: str,
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = getter()
            if predicate(last):
                return last
        except (OSError, URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
            pass
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {label}: {last!r}")


def api(
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 30,
    expected_error: bool = False,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        BASE + path,
        data=data,
        method="POST" if payload is not None else "GET",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": BASE,
            **ACCESS,
            **(headers or {}),
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        try:
            detail = json.load(error)
        except (ValueError, OSError):
            detail = {"error": f"HTTP {error.code}"}
        if expected_error:
            return error.code, detail
        raise AssertionError(f"{path}: HTTP {error.code}: {detail}") from error


def gateway_status(path: str = "/api/state", timeout: float = 5) -> int:
    try:
        return api(path, timeout=timeout, expected_error=True)[0]
    except (OSError, URLError, TimeoutError):
        return 0


def wait_api(
    path: str, predicate: Callable[[dict[str, Any]], bool], timeout: float, label: str
) -> dict[str, Any]:
    def get() -> dict[str, Any] | None:
        status, value = api(path, timeout=10, expected_error=True)
        if status in {502, 503}:
            return None
        assert_that(status == 200, f"{path} returned non-retryable HTTP status", status)
        return value

    return wait_for(
        get,
        lambda value: value is not None and predicate(value),
        timeout=timeout,
        label=label,
    )


def wait_job(job_id: str, timeout: float = 240) -> dict[str, Any]:
    return wait_api(
        f"/api/jobs/{quote(job_id)}",
        lambda value: value.get("status") in TERMINAL,
        timeout,
        f"job {job_id}",
    )


def browser(arguments: list[str], *, timeout: float = 60) -> str:
    assert_that(BROWSER_ENV is not None, "owned browser daemon is not configured")
    completed = subprocess.run(
        ["agent-browser", "--session", SESSION, *arguments],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=BROWSER_ENV,
    )
    assert_that(
        completed.returncode == 0,
        "agent-browser command failed",
        {
            "arguments": [redact(item) for item in arguments],
            "stdout": redact(completed.stdout[-1000:]),
            "stderr": redact(completed.stderr[-1000:]),
        },
    )
    return completed.stdout.strip()


def start_browser_daemon(socket_dir: Path, log_path: Path) -> subprocess.Popen[str]:
    global BROWSER_ENV
    cli = Path(shutil.which("agent-browser") or "").resolve()
    package = cli.parent.parent
    daemon = package / "dist" / "daemon.js"
    assert_that(daemon.is_file(), "agent-browser daemon.js is unavailable", str(daemon))
    socket_dir.mkdir(mode=0o700, exist_ok=True)
    environment = os.environ.copy()
    environment.update(
        {
            "AGENT_BROWSER_DAEMON": "1",
            "AGENT_BROWSER_HOME": str(package),
            "AGENT_BROWSER_SESSION": SESSION,
            "AGENT_BROWSER_SOCKET_DIR": str(socket_dir),
        }
    )
    BROWSER_ENV = environment
    with log_path.open("w") as log:
        process = subprocess.Popen(
            [shutil.which("node") or "node", str(daemon)],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
    socket_path = socket_dir / f"{SESSION}.sock"

    def ready() -> bool:
        if process.poll() is not None or not socket_path.exists():
            return False
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(0.2)
            client.connect(str(socket_path))
            return True
        except OSError:
            return False
        finally:
            client.close()

    try:
        wait_for(ready, bool, timeout=15, label="owned agent-browser daemon socket")
    except BaseException:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        raise AssertionError(
            f"owned agent-browser daemon failed (exit {process.returncode}): "
            f"{redact(log_path.read_text(errors='replace')[-1000:])}"
        )
    return process


def browser_eval(source: str, *, timeout: float = 60) -> Any:
    response = json.loads(browser(["--json", "eval", source], timeout=timeout))
    assert_that(response.get("success") is True, "browser evaluation failed", response)
    return response.get("data", {}).get("result")


def ssh(
    command: str, *, data: bytes | None = None, timeout: float = 90
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", HOST, command],
        input=data,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def ssh_json(script: str, *arguments: str, timeout: float = 90) -> Any:
    command = "python3 - " + " ".join(shlex.quote(item) for item in arguments)
    completed = ssh(command, data=script.encode(), timeout=timeout)
    assert_that(
        completed.returncode == 0,
        "owned remote inspection failed",
        {
            "returncode": completed.returncode,
            "stderr": completed.stderr.decode(errors="replace")[-500:],
        },
    )
    return json.loads(completed.stdout.decode())


REMOTE_PROCESSES = r"""
import json, os, sys
root = int(sys.argv[1])
rows = []
for line in os.popen("ps -eo pid=,ppid=,comm=").read().splitlines():
    fields = line.split(None, 2)
    if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
        rows.append((int(fields[0]), int(fields[1]), fields[2]))
owned = {root}
changed = True
while changed:
    changed = False
    for pid, ppid, _ in rows:
        if ppid in owned and pid not in owned:
            owned.add(pid); changed = True
print(json.dumps([{"pid": p, "ppid": q, "comm": c} for p, q, c in rows if p in owned]))
"""


def remote_owned(host_pid: int) -> list[dict[str, Any]]:
    return ssh_json(REMOTE_PROCESSES, str(host_pid))


def remote_alive(pid: int) -> bool:
    script = "import json,os,sys\ntry: os.kill(int(sys.argv[1]),0); print('true')\nexcept ProcessLookupError: print('false')\n"
    return bool(ssh_json(script, str(pid)))


def kill_owned_lint_worker(host_pid: int) -> int:
    """Kill only a lint worker proven to descend from this harness's remote host."""
    script = r"""
import json, os, signal, sys
root = int(sys.argv[1])
rows = []
for name in os.listdir('/proc'):
    if not name.isdigit(): continue
    try:
        fields = open(f'/proc/{name}/stat').read().split()
        rows.append((int(name), int(fields[3])))
    except (FileNotFoundError, PermissionError, ProcessLookupError, ValueError):
        pass
owned = {root}
changed = True
while changed:
    changed = False
    for pid, ppid in rows:
        if ppid in owned and pid not in owned:
            owned.add(pid); changed = True
matches = []
for pid, ppid in rows:
    if pid not in owned: continue
    try: command = open(f'/proc/{pid}/cmdline', 'rb').read().split(b'\0')
    except (FileNotFoundError, PermissionError, ProcessLookupError): continue
    if any(part.endswith(b'engine_bridge.py') for part in command) and b'lint-worker' in command:
        matches.append((pid, ppid))
if len(matches) != 1:
    print(json.dumps({'count': len(matches)})); raise SystemExit(3)
pid, ppid = matches[0]
os.kill(pid, signal.SIGKILL)
print(json.dumps({'pid': pid, 'ppid': ppid}))
"""
    result = ssh_json(script, str(host_pid))
    assert_that(
        isinstance(result.get("pid"), int),
        "owned lint worker was not identified",
        result,
    )
    return int(result["pid"])


def local_processes() -> list[dict[str, Any]]:
    output = subprocess.check_output(
        ["ps", "-axo", "pid=,ppid=,pgid=,comm="], text=True
    )
    rows = []
    for line in output.splitlines():
        fields = line.strip().split(None, 3)
        if len(fields) == 4 and all(item.isdigit() for item in fields[:3]):
            rows.append(
                {
                    "pid": int(fields[0]),
                    "ppid": int(fields[1]),
                    "pgid": int(fields[2]),
                    "comm": fields[3],
                }
            )
    return rows


def descendants(root_pid: int) -> list[dict[str, Any]]:
    rows = local_processes()
    owned = {root_pid}
    changed = True
    while changed:
        changed = False
        for row in rows:
            if row["ppid"] in owned and row["pid"] not in owned:
                owned.add(row["pid"])
                changed = True
    return [row for row in rows if row["pid"] in owned]


def owned_serve(launcher_pid: int) -> int:
    matches = []
    for row in descendants(launcher_pid):
        if Path(row["comm"]).name != "ssh":
            continue
        arguments = subprocess.check_output(
            ["ps", "-p", str(row["pid"]), "-o", "args="], text=True
        )
        if "remote_host.py serve" in arguments:
            matches.append(row)
    assert_that(
        len(matches) == 1,
        "launcher must own exactly one SSH serve process",
        [{key: row[key] for key in ("pid", "ppid", "comm")} for row in matches],
    )
    return int(matches[0]["pid"])


def launcher_service_log_text() -> str:
    launcher_text = LAUNCHER_LOG.read_text(errors="replace")
    service_logs = re.findall(r"Service log: (.+)", launcher_text)
    assert_that(service_logs, "launcher did not print its service log path")
    service_log = Path(service_logs[-1].strip())
    assert_that(
        service_log.is_file(), "launcher service log is unavailable", str(service_log)
    )
    return service_log.read_text(errors="replace")


def remote_identity() -> tuple[str, int, int]:
    text = launcher_service_log_text()
    matches = re.findall(
        r"backend listening on remote 127\.0\.0\.1:\d+; log (\S*studio-[0-9-]+-(\d+)\.log)",
        text,
    )
    assert_that(matches, "launcher did not record the owned remote log")
    remote_log, host_pid_text = matches[-1]
    host_pid = int(host_pid_text)
    processes = remote_owned(host_pid)
    backends = [
        item
        for item in processes
        if item["pid"] != host_pid and item["comm"].startswith("python")
    ]
    assert_that(
        backends, "remote host process has no owned backend descendant", processes
    )
    direct = [item for item in backends if item["ppid"] == host_pid]
    backend = direct[0] if direct else backends[0]
    return remote_log, host_pid, int(backend["pid"])


def assert_backend_digest(expected_digest: str) -> None:
    text = launcher_service_log_text()
    assert_that(
        re.search(
            rf"\[remote [^]]+\] backend {re.escape(expected_digest[:20])} (?:installed|present)",
            text,
        )
        is not None,
        "remote backend cache prefix does not match the candidate server bundle",
        expected_digest[:20],
    )


def remote_closure(host_pid: int) -> set[int]:
    return {int(item["pid"]) for item in remote_owned(host_pid)}


def make_fixture(local_project: Path) -> None:
    for relative in DEMO_FILES:
        source = ROOT / "demo" / relative
        target = local_project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    orders = local_project / "data" / "orders.csv"
    orders.write_text(orders.read_text() + "O1999,C001,111111,paid,2026-11-12\n")
    probe = local_project / "seeknal" / "transforms" / "lock_probe.py"
    probe.write_text(
        "from pathlib import Path\n"
        "from seeknal.pipeline import transform\n\n"
        "Path('lock-probe-imported.marker').write_text('explicit run imported module\\n')\n\n"
        "@transform(name='lock_probe', inputs=['transform.clean_orders'])\n"
        "def lock_probe(ctx):\n"
        "    import importlib.metadata\n"
        "    import json\n"
        "    import seeknal\n"
        "    import sys\n"
        "    import time\n"
        "    Path('lock-probe-running.marker').write_text(json.dumps({\n"
        "        'python': list(sys.version_info[:2]),\n"
        "        'seeknal_file': seeknal.__file__,\n"
        "        'seeknal_version': importlib.metadata.version('seeknal'),\n"
        "    }))\n"
        "    time.sleep(12)\n"
        "    return ctx.ref('transform.clean_orders')\n"
    )


def upload_fixture(local_project: Path, remote_path: str) -> None:
    payload = io.BytesIO()
    with tarfile.open(
        fileobj=payload, mode="w:gz", format=tarfile.PAX_FORMAT
    ) as archive:
        for path in sorted(local_project.rglob("*")):
            relative = path.relative_to(local_project)
            if path.is_file():
                info = archive.gettarinfo(str(path), arcname=relative.as_posix())
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                with path.open("rb") as source:
                    archive.addfile(info, source)
    command = f"umask 077; mkdir -- {shlex.quote(remote_path)} && chmod 700 -- {shlex.quote(remote_path)} && tar -xzf - -C {shlex.quote(remote_path)}"
    completed = ssh(command, data=payload.getvalue(), timeout=120)
    assert_that(
        completed.returncode == 0,
        "remote fixture upload failed",
        completed.stderr.decode(errors="replace")[-500:],
    )


def cleanup_remote(remote_path: str) -> bool:
    script = r"""
import json, os, shutil, sys
path = os.path.realpath(sys.argv[1])
prefix = "/tmp/seeknal-studio-v1-"
ok = path.startswith(prefix) and path != prefix and os.path.dirname(path) == "/tmp"
if not ok: raise SystemExit(2)
shutil.rmtree(path, ignore_errors=False)
print(json.dumps(not os.path.exists(path)))
"""
    return bool(ssh_json(script, remote_path))


def set_editor(value: str, caret: int) -> None:
    browser_eval(
        "(()=>{const e=document.querySelector('#code-editor');"
        f"e.value={json.dumps(value)};e.setSelectionRange({caret},{caret});"
        "e.dispatchEvent(new Event('input',{bubbles:true}));e.focus();return true})()"
    )


def popup() -> dict[str, Any]:
    return browser_eval(
        "(()=>{const p=document.querySelector('#completion-popup'),e=document.querySelector('#code-editor');"
        "return {hidden:p.hidden,labels:[...p.querySelectorAll('.completion-option')].map(x=>x.dataset.label||x.textContent.trim()),"
        "active:e.getAttribute('aria-activedescendant'),focused:document.activeElement===e}})()"
    )


def trigger_completion() -> None:
    browser_eval(
        "(()=>{const e=document.querySelector('#code-editor');e.focus();e.dispatchEvent(new KeyboardEvent('keydown',{key:'i',ctrlKey:true,bubbles:true}));return true})()"
    )


def completion_buffer(prefix: str = "am") -> tuple[str, str, int]:
    original = api(f"/api/file?path={quote(TRANSFORM)}")[1]["content"]
    changed = original.replace("o.order_id", f"o.{prefix}", 1)
    return original, changed, changed.index(f"o.{prefix}") + len(f"o.{prefix}")


def utf16_position(
    content: str, needle: str, offset: int | None = None
) -> dict[str, int]:
    index = content.rindex(needle) + (len(needle) if offset is None else offset)
    line = content.count("\n", 0, index)
    fragment = content[content.rfind("\n", 0, index) + 1 : index]
    return {"line": line, "character": len(fragment.encode("utf-16-le")) // 2}


def complete(
    content: str, needle: str, *, version: int, offset: int | None = None
) -> dict[str, Any]:
    status, result = api(
        "/api/completion",
        {
            "path": TRANSFORM,
            "content": content,
            "version": version,
            "position": utf16_position(content, needle, offset),
        },
    )
    assert_that(
        status == 200 and result.get("version") == version,
        "remote completion API failed",
        result,
    )
    assert_that(
        result.get("content_sha256") == hashlib.sha256(content.encode()).hexdigest(),
        "completion response is not bound to the exact buffer",
        result,
    )
    return result


def verify_remote_completion_vectors(receipt: dict[str, Any]) -> None:
    header = (
        "kind: transform\nname: x\ninputs:\n"
        "  - ref: source.orders\n  - ref: source.customers\ntransform: |\n"
    )

    def labels(result: dict[str, Any]) -> list[str]:
        return [item["label"] for item in result.get("items", [])]

    cte = complete(
        header
        + "  WITH first AS (SELECT * FROM \n  ),\n  later AS (SELECT 2)\n  SELECT 1\n",
        "FROM ",
        version=101,
    )
    assert_that(
        "later" in labels(cte), "future CTE missing from remote completion", cte
    )
    unclosed = complete(
        header + "  SELECT * FROM ref('source.or\n", "source.or", version=102
    )
    assert_that(
        "source.orders" in labels(unclosed),
        "unclosed ref completion failed remotely",
        unclosed,
    )
    inputs = complete(
        "kind: transform\nname: x\ninputs:\n  - ref: source.or\ntransform: SELECT 1\n",
        "source.or",
        version=103,
    )
    assert_that(
        "source.orders" in labels(inputs),
        "YAML input completion failed remotely",
        inputs,
    )
    fallback = complete(header + "  SELECT am FROM (\n", "am", version=104)
    assert_that(
        "amount" in labels(fallback)
        and all("not resolved" in item.get("detail", "") for item in fallback["items"]),
        "parse fallback completion failed remotely",
        fallback,
    )
    nonbmp_content = header + "  SELECT '😀', o.am FROM source.orders o\n"
    nonbmp = complete(nonbmp_content, "am", version=105)
    replace = nonbmp["replace"]
    line = nonbmp_content.splitlines()[replace["start"]["line"]]
    selected = line.encode("utf-16-le")[
        replace["start"]["character"] * 2 : replace["end"]["character"] * 2
    ].decode("utf-16-le")
    assert_that(
        selected == "am",
        "remote replacement range is not UTF-16 correct",
        {"selected": selected, "replace": replace},
    )
    left = complete(
        header + "  SELECT amount FROM source.orders\n\n", "\n", version=106, offset=0
    )
    assert_that(
        "amount" in labels(left),
        "column-zero literal-block completion failed remotely",
        left,
    )
    nonblank = header + "  SELECT amount\n"
    status, negative = api(
        "/api/completion",
        {
            "path": TRANSFORM,
            "content": nonblank,
            "version": 107,
            "position": {"line": 6, "character": 0},
        },
    )
    assert_that(
        status == 200
        and negative.get("context") is None
        and negative.get("items") == [],
        "column zero left of indented SQL incorrectly offered completion",
        negative,
    )
    record(
        receipt,
        "remote completion API covers future CTE, UTF-16, unclosed ref, inputs, fallback, and left indent",
        {
            "versions": [101, 102, 103, 104, 105, 106, 107],
            "future_cte_below_cursor": "later",
            "utf16_replaced": selected,
            "column_zero_nonblank_items": 0,
        },
    )


def verify_lint_worker_recovery(receipt: dict[str, Any]) -> None:
    content = "kind: transform\nname: x\ninputs:\n  - ref: source.orders\ntransform: |\n  SELECT o.am FROM source.orders o\n"
    before = complete(content, "am", version=201)
    _, host_pid, _ = remote_identity()
    worker_pid = kill_owned_lint_worker(host_pid)
    wait_for(
        lambda: remote_alive(worker_pid),
        lambda alive: not alive,
        timeout=10,
        label="owned lint worker crash",
    )
    after = complete(content, "am", version=202)
    assert_that(
        [item["label"] for item in before["items"]]
        == [item["label"] for item in after["items"]],
        "completion did not recover after owned lint-worker crash",
        {"before": before, "after": after},
    )
    owned_after = remote_owned(host_pid)
    assert_that(
        any(item["pid"] != worker_pid for item in owned_after),
        "remote backend did not retain/restart owned descendants",
        owned_after,
    )
    record(
        receipt,
        "an owned remote lint-worker crash is reaped and the next completion recovers",
        {
            "old_worker_pid": worker_pid,
            "recovered_version": after["version"],
        },
    )


def verify_remote_ui(receipt: dict[str, Any]) -> None:
    browser_eval(
        "(async()=>{await studio.selectNode('transform.clean_orders');studio.setMainView('yaml');return studio.snapshot()})()"
    )
    wait_for(
        lambda: browser_eval("studio.snapshot()"),
        lambda value: value.get("selectedFile") == TRANSFORM,
        timeout=20,
        label="remote clean_orders editor",
    )
    original, changed, caret = completion_buffer("am")
    set_editor(changed, caret)
    trigger_completion()
    opened = wait_for(
        popup,
        lambda value: not value["hidden"],
        timeout=10,
        label="remote completion popup",
    )
    assert_that(
        any(label.startswith("amount") for label in opened["labels"]),
        "remote completion omitted amount",
        opened,
    )
    browser(["press", "Enter"])
    assert_that(
        "o.amount" in browser_eval("document.querySelector('#code-editor').value"),
        "Enter did not accept remote completion",
    )
    browser(["press", "Meta+z"])
    assert_that(
        browser_eval("document.querySelector('#code-editor').value") == changed,
        "remote completion was not one undo unit",
    )

    browser_eval(
        "(()=>{const real=window.fetch.bind(window);window.__sshRealFetch=real;window.fetch=(i,n)=>String(i).endsWith('/api/completion')?new Promise((r,j)=>setTimeout(()=>real(i,n).then(r,j),500)):real(i,n);return true})()"
    )
    set_editor(changed, caret)
    trigger_completion()
    newer = changed.replace("o.am", "o.zz", 1)
    set_editor(newer, newer.index("o.zz") + 4)
    time.sleep(0.8)
    stale = popup()
    assert_that(
        stale["hidden"]
        or not any(label.startswith("amount") for label in stale["labels"]),
        "stale remote reply reopened old items",
        stale,
    )
    browser_eval("window.fetch=window.__sshRealFetch;delete window.__sshRealFetch")

    set_editor(original, original.index("source.orders") + len("source.or"))
    wait_for(
        lambda: browser_eval(
            "({symbols:studio.state.diagnostics.symbols,version:studio.state.diagnostics.version,path:studio.state.selectedFile})"
        ),
        lambda value: isinstance(value.get("symbols"), dict)
        and value["symbols"].get("path") == value["path"]
        and value["symbols"].get("version") == value["version"],
        timeout=20,
        label="remote symbols",
    )
    browser(["press", "Shift+F12"])
    hover = wait_for(
        lambda: browser_eval(
            "({hidden:document.querySelector('#diagnostic-tooltip').hidden,text:document.querySelector('#diagnostic-tooltip').textContent})"
        ),
        lambda value: value["hidden"] is False and "orders" in value["text"].lower(),
        timeout=10,
        label="remote hover",
    )
    set_editor(original, original.index("source.orders") + 3)
    wait_for(
        lambda: browser_eval(
            "({symbols:studio.state.diagnostics.symbols,version:studio.state.diagnostics.version,path:studio.state.selectedFile})"
        ),
        lambda value: isinstance(value.get("symbols"), dict)
        and value["symbols"].get("path") == value["path"]
        and value["symbols"].get("version") == value["version"],
        timeout=20,
        label="fresh remote definition symbols",
    )
    browser(["press", "F12"])
    definition = wait_for(
        lambda: browser_eval("studio.snapshot()"),
        lambda value: value.get("selectedFile") == "seeknal/sources/orders.yml",
        timeout=15,
        label="remote definition",
    )
    record(
        receipt,
        "remote keyboard completion, one-step undo, stale suppression, hover, and F12 work",
        {
            "completion_options": len(opened["labels"]),
            "hover": hover["text"],
            "definition": definition["selectedFile"],
        },
    )


# Records every /api/completion and /api/diagnostics request made while the
# latency probe is installed: timing relative to probe install, HTTP status,
# abort, the editor version when the reply arrived, and the server's
# elapsed_ms (includes lint-worker queue wait) / unavailable / superseded.
LATENCY_FETCH_PROBE = r"""(()=>{if(window.__latProbe)window.fetch=window.__latProbe.real;
const real=window.fetch.bind(window),probe={real,t0:performance.now(),iter:null,log:[]};window.__latProbe=probe;
window.fetch=(input,init)=>{const url=String(input&&input.url||input);
const kind=url.endsWith('/api/completion')?'completion':url.endsWith('/api/diagnostics')?'diagnostics':null;
if(!kind)return real(input,init);let body=null;try{body=JSON.parse(init&&init.body||'null')}catch(_){}
const entry={kind,iter:probe.iter,version:body&&body.version,start:performance.now()-probe.t0,end:null,abort_at:null,
status:null,aborted:false,error:null,parsed:false,ui_version:null,server_version:null,elapsed_ms:null,unavailable:null,
superseded:null,items:null};
probe.log.push(entry);const signal=init&&init.signal;
if(signal)signal.addEventListener('abort',()=>{entry.aborted=true;entry.abort_at=performance.now()-probe.t0},{once:true});
return real(input,init).then(response=>{entry.end=performance.now()-probe.t0;entry.status=response.status;
try{entry.ui_version=studio.state.diagnostics.version}catch(_){}
response.clone().json().then(v=>{entry.server_version=v.version??null;entry.elapsed_ms=v.elapsed_ms??null;
entry.unavailable=v.unavailable??v.error??null;entry.superseded=v.superseded??null;
entry.items=Array.isArray(v.items)?v.items.length:Array.isArray(v.diagnostics)?v.diagnostics.length:null})
.catch(error=>{entry.error=String(error&&error.name||error)}).finally(()=>{entry.parsed=true});return response},
error=>{entry.end=performance.now()-probe.t0;entry.parsed=true;entry.error=String(error&&error.name||error);
if(error&&error.name==='AbortError')entry.aborted=true;throw error})};return true})()"""


def latency_loop_source(expected: str, caret: int, *, runs: int) -> str:
    """One untimed warm-up Ctrl+I, then ``runs`` timed Ctrl+I to visible popup.
    The buffer is not touched (no input event, so no new lint is scheduled).
    A popup left open (for example by the automatic completion that follows
    the edit) is closed first so every press measures a real round trip.
    A hidden popup after the poll budget is a recorded sample, not an
    exception, so the fetch log is always returned and fetch is restored."""
    return (
        "(async()=>{const probe=window.__latProbe,e=document.querySelector('#code-editor'),"
        "p=document.querySelector('#completion-popup'),samples=[],sleep=n=>new Promise(r=>setTimeout(r,n));"
        "let loop=null,warmup=null;"
        "const press=async(iter)=>{const open=!p.hidden;"
        "if(open){e.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));await sleep(5)}"
        "if(!p.hidden)throw Error('completion popup did not close before timing');"
        "probe.iter=iter;const s=performance.now();"
        "e.dispatchEvent(new KeyboardEvent('keydown',{key:'i',ctrlKey:true,bubbles:true}));"
        "let n=0;for(;n<500&&p.hidden;n++)await sleep(2);"
        "const sample={index:iter,ms:performance.now()-s,popup:!p.hidden,polls:n,start:s-probe.t0,closed_open_popup_first:open,"
        "requests:probe.log.filter(x=>x.iter===iter).length};"
        "if(p.hidden){const late=performance.now()+10000;"
        "while(performance.now()<late&&p.hidden&&probe.log.some(x=>x.iter===iter&&!x.parsed))await sleep(10);"
        "sample.late_popup=!p.hidden;sample.waited_ms=Math.round((performance.now()-s)*100)/100}"
        "e.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));await sleep(5);return sample};"
        "try{"
        f"if(e.value!=={json.dumps(expected)})throw Error('latency buffer changed before timing');"
        f"e.focus();e.setSelectionRange({caret},{caret});"
        "warmup=await press('warmup');"
        "loop=performance.now()-probe.t0;"
        f"for(let i=0;i<{runs};i++)samples.push(await press(i));"
        "probe.iter=null;const until=performance.now()+5000;"
        "while(performance.now()<until&&probe.log.some(x=>!x.parsed&&!x.aborted))await sleep(20);"
        "}finally{window.fetch=probe.real;delete window.__latProbe}"
        "const r=x=>x==null?null:Math.round(x*100)/100,rel=x=>x==null?null:r(x-loop);"
        "const fix=x=>({...x,ms:r(x.ms),start:rel(x.start)});"
        "return {loop_start_after_probe_ms:r(loop),warmup:fix(warmup),samples:samples.map(fix),"
        "fetch_log:probe.log.map(x=>({...x,start:rel(x.start),end:rel(x.end),abort_at:rel(x.abort_at),"
        "duration:x.end==null?null:r(x.end-x.start)}))}})()"
    )


def latency_stats(values: list[float]) -> dict[str, Any]:
    ordered = sorted(values)
    middle = len(ordered) // 2
    median = (
        ordered[middle]
        if len(ordered) % 2
        else (ordered[middle - 1] + ordered[middle]) / 2
    )
    return {
        "min_ms": round(ordered[0], 2),
        "median_ms": round(median, 2),
        # Nearest-rank p95: for 20 samples this is the 19th smallest value, so
        # a single outlier is invisible here; max_ms and the stall gate cover it.
        "p95_ms": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 2),
        "max_ms": round(ordered[-1], 2),
    }


LATENCY_STALL_MS = 1000


def completion_latency(receipt: dict[str, Any]) -> None:
    browser_eval(LATENCY_FETCH_PROBE)
    try:
        browser_eval(
            "(async()=>{await studio.selectNode('transform.clean_orders');return true})()"
        )
        _, changed, caret = completion_buffer("am")
        # Edit once, then wait until the lint for exactly this buffer version
        # has replied, so no lint (cold after the preceding worker restart, or
        # the 350 ms debounced one) shares the serialized worker with the
        # timed completions.
        set_editor(changed, caret)
        settle_started = time.monotonic()
        settled = wait_for(
            lambda: browser_eval(
                "({symbols:studio.state.diagnostics.symbols,version:studio.state.diagnostics.version,"
                "path:studio.state.selectedFile,inflight:!!studio.state.diagnostics.controller})"
            ),
            lambda value: isinstance(value.get("symbols"), dict)
            and value["symbols"].get("path") == value["path"]
            and value["symbols"].get("version") == value["version"]
            and not value["inflight"],
            timeout=20,
            label="latency buffer diagnostics to settle",
        )
        settle_ms = round((time.monotonic() - settle_started) * 1000, 1)
        measured = browser_eval(latency_loop_source(changed, caret, runs=20), timeout=150)
    finally:
        try:
            browser_eval(
                "(()=>{if(window.__latProbe){window.fetch=window.__latProbe.real;delete window.__latProbe}return true})()"
            )
        except (AssertionError, OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass
    samples = measured["samples"]
    warmup = measured["warmup"]
    stats = latency_stats([float(sample["ms"]) for sample in samples])
    no_popup = [sample["index"] for sample in samples if not sample["popup"]]
    stalls = [
        {"index": sample["index"], "ms": sample["ms"]}
        for sample in samples
        if sample["ms"] > LATENCY_STALL_MS
    ]
    evidence = {
        "samples": len(samples),
        "warm": {
            "lint_settled_for_version": settled["version"],
            "lint_settle_wait_ms": settle_ms,
            "untimed_warmup_completion_ms": warmup["ms"],
            "untimed_warmup_popup": warmup["popup"],
            "untimed_warmup_requests": warmup["requests"],
        },
        "boundary": "remote request to local browser popup",
        **stats,
        "stall_gate_ms": LATENCY_STALL_MS,
        "raw_samples_ms": [sample["ms"] for sample in samples],
        "sample_detail": samples,
        "warmup_detail": warmup,
        "no_popup_iterations": no_popup,
        "stalls": stalls,
        "loop_start_after_probe_ms": measured["loop_start_after_probe_ms"],
        "fetch_log": measured["fetch_log"],
    }
    if no_popup:
        replies = [
            entry
            for entry in measured["fetch_log"]
            if entry["kind"] == "completion" and entry["iter"] in no_popup
        ]
        blocker(receipt, "SSH completion popup never appeared", evidence)
        raise AssertionError(
            f"completion popup did not appear on iterations {no_popup} "
            f"(p95 {stats['p95_ms']} ms, max {stats['max_ms']} ms); "
            f"captured completion replies: {json.dumps(replies, sort_keys=True)}"
        )
    if stalls:
        blocker(
            receipt,
            f"SSH completion stalled over {LATENCY_STALL_MS} ms after warm-up and lint settling: "
            + json.dumps(stalls),
            evidence,
        )
    elif stats["p95_ms"] > 250:
        blocker(
            receipt,
            "SSH completion p95 exceeds 250 ms and requires the documented mitigation",
            evidence,
        )
    else:
        record(
            receipt, "SSH completion request-to-popup p95 is at most 250 ms", evidence
        )


def run_and_repl(receipt: dict[str, Any], remote_path: str) -> None:
    marker_script = (
        "import json,os,sys\n"
        "print(json.dumps({name:os.path.exists(os.path.join(sys.argv[1],name)) for name in "
        "['lock-probe-imported.marker','lock-probe-running.marker']}))\n"
    )
    markers_before = ssh_json(marker_script, remote_path)
    assert_that(
        not any(markers_before.values()),
        "graph/lint imported Python before explicit Run",
        markers_before,
    )
    status, started = api("/api/jobs", {"action": "run"})
    assert_that(status == 202, "remote run rejected", started)
    record(
        receipt,
        "remote explicit run was accepted",
        {"run_job": started["id"]},
    )

    def function_entered_or_failed() -> bool:
        markers = ssh_json(marker_script, remote_path)
        if markers["lock-probe-running.marker"]:
            return True
        job = api(f"/api/jobs/{quote(started['id'])}")[1]
        if job.get("status") in TERMINAL:
            detail = {
                "status": job.get("status"),
                "exit_code": job.get("exit_code"),
                "logs": redact(str(job.get("logs", ""))[-4000:]),
                "markers": markers,
            }
            raise AssertionError(
                f"remote run ended before Python function entry: {json.dumps(detail, sort_keys=True)}"
            )
        return False

    running_before = wait_api(
        f"/api/jobs/{quote(started['id'])}",
        lambda value: value.get("status") == "running",
        30,
        "remote run to hold execution lock",
    )
    assert_that(running_before["status"] == "running", "remote run did not start")
    wait_for(
        function_entered_or_failed,
        bool,
        timeout=60,
        label="remote Python transform execution marker",
    )
    runtime_metadata = ssh_json(
        "import json,os,sys\npath=os.path.join(sys.argv[1],'lock-probe-running.marker');"
        "print(open(path).read())\n",
        remote_path,
    )
    assert_that(
        runtime_metadata.get("python") == [3, 11]
        and runtime_metadata.get("seeknal_version") == "2.14.0"
        and "/.cache/seeknal-studio/runtimes/"
        in str(runtime_metadata.get("seeknal_file", "")),
        "remote Python transform did not use the pinned cached runtime",
        runtime_metadata,
    )
    record(
        receipt,
        "remote Python transform entered under the pinned cached runtime",
        runtime_metadata,
    )
    original, changed, caret = completion_buffer("am")
    set_editor(changed, caret)
    trigger_completion()
    locked = wait_for(
        popup,
        lambda value: not value["hidden"],
        timeout=10,
        label="completion while execution lock held",
    )
    assert_that(
        any(label.startswith("amount") for label in locked["labels"]),
        "completion blocked by remote execution lock",
        locked,
    )
    running_after = api(f"/api/jobs/{quote(started['id'])}")[1]
    assert_that(
        running_after.get("status") == "running",
        "remote run released its execution lock before completion popup",
        {
            "status": running_after.get("status"),
            "exit_code": running_after.get("exit_code"),
        },
    )
    browser(["press", "Escape"])
    set_editor(original, len(original))
    wait_for(
        lambda: browser_eval("studio.snapshot()"),
        lambda value: value.get("dirty") is False,
        timeout=10,
        label="remote editor restored after locked completion",
    )
    run = wait_job(started["id"], 300)
    assert_that(
        run.get("status") == "succeeded",
        "remote pipeline run failed",
        {"status": run.get("status"), "exit_code": run.get("exit_code")},
    )
    preview = api("/api/preview?node=transform.customer_ltv")[1]

    def exact_integer(value: Any) -> int:
        number = Decimal(str(value))
        assert_that(
            number.is_finite() and number == number.to_integral_value(),
            "remote preview value is not an exact integer",
            value,
        )
        return int(number)

    columns = preview.get("columns", [])
    observed = {
        str(mapped["customer_id"]): {
            "customer_name": mapped["customer_name"],
            "segment": mapped["segment"],
            "lifetime_value": exact_integer(mapped["lifetime_value"]),
            "orders": exact_integer(mapped["orders"]),
        }
        for row in preview.get("rows", [])
        for mapped in [dict(zip(columns, row, strict=True))]
    }
    expected = {
        "C001": {
            "customer_name": "Ayu",
            "segment": "Retail",
            "lifetime_value": 451111,
            "orders": 3,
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
    assert_that(
        preview.get("fresh") is True and observed == expected,
        "remote transformed output differs from the synthetic value oracle",
        {"preview": preview, "observed": observed},
    )
    status, repl = api("/api/repl/start", {})
    assert_that(status == 202, "remote REPL start rejected", repl)
    ready = wait_api(
        "/api/repl/status", lambda value: value.get("ready") is True, 180, "remote REPL"
    )
    status, query = api("/api/repl/query", {"sql": "SELECT COUNT(*) AS n FROM orders"})
    assert_that(status == 202, "remote REPL query rejected", query)
    result = wait_api(
        f"/api/repl/query?id={quote(query['query_id'])}",
        lambda value: value.get("status") in TERMINAL,
        120,
        "remote count",
    )
    row = result["rows"][0]
    count = int(row[0] if isinstance(row, list) else next(iter(row.values())))
    assert_that(
        result["status"] == "succeeded" and count == 7,
        "remote REPL did not see remote-only row",
        result,
    )
    record(
        receipt,
        "completion remains live during an actual locked remote run and REPL is remote-project-bound",
        {
            "run_job": run["id"],
            "source_orders": count,
            "project_path": ready.get("project_path"),
            "customer_ltv": observed,
        },
    )


def switch_workspace(
    workspace_id: str, kind: str, path: str, timeout: float = 900
) -> dict[str, Any]:
    status, response = api("/api/workspaces/open", {"id": workspace_id})
    assert_that(status == 202, f"{kind} workspace switch rejected", response)
    wait_api(
        "/api/workspaces",
        lambda value: (value.get("current") or {}).get("kind") == kind,
        timeout,
        f"{kind} workspace",
    )
    state = wait_api(
        "/api/state",
        lambda value: value.get("project_path") == path,
        timeout,
        f"{kind} state",
    )
    if state["trusted"]:
        return state
    api("/api/trust", {"path": path, "trusted": True})
    return api("/api/state")[1]


def assert_gateway_graph(receipt: dict[str, Any], phase: str) -> None:
    status, payload = api("/api/graph", expected_error=True)
    assert_that(
        status == 200,
        f"remote gateway graph failed during {phase}",
        redact(json.dumps(payload, sort_keys=True)[:1500]),
    )
    record(
        receipt,
        f"remote gateway graph is ready during {phase}",
        {"status": status, "nodes": len(payload.get("nodes", []))},
    )


def reload_and_assert_project(kind: str, path: str) -> None:
    browser(["reload"])
    try:
        project = wait_for(
            lambda: browser_eval(
                "window.studio?{path:studio.state.project?.project_path,remote:studio.state.project?.remote||null}:null"
            ),
            lambda value: isinstance(value, dict) and value.get("path") == path,
            timeout=60,
            label=f"browser {kind} project binding",
        )
    except AssertionError as error:
        diagnostic = browser_eval(
            "(async()=>{const get=async p=>{try{const r=await fetch(p),body=(await r.text()).slice(0,1200);return {status:r.status,body}}catch(e){return {status:0,error:String(e)}}};"
            "return {project:window.studio?.state?.project||null,status:document.querySelector('#status-message')?.textContent||'',"
            "banners:[...document.querySelectorAll('.fatal-banner')].map(x=>x.textContent).slice(-5),"
            "body:document.body?.innerText?.slice(0,2000)||'',state:await get('/api/state'),graph:await get('/api/graph')}})()"
        )
        raise AssertionError(
            f"browser {kind} binding failed: {redact(json.dumps(diagnostic, sort_keys=True))}"
        ) from error
    if kind == "ssh":
        assert_that(
            isinstance(project["remote"], dict)
            and project["remote"].get("host") == HOST
            and project["remote"].get("path") == path,
            "browser is not bound to the expected SSH project",
            project,
        )
    else:
        assert_that(
            project["remote"] is None,
            "browser retained stale remote project state",
            project,
        )


def half_open(
    launcher_pid: int, receipt: dict[str, Any], *, expect_reconnect: bool
) -> tuple[int, int]:
    serve_pid = owned_serve(launcher_pid)
    _, host_pid, backend_pid = remote_identity()
    before_runtime = api("/api/state")[1]["runtime_id"]
    started = time.monotonic()
    print("PHASE half-open heartbeat cleanup", flush=True)
    os.kill(serve_pid, signal.SIGSTOP)
    try:
        wait_for(
            lambda: remote_alive(backend_pid),
            lambda alive: not alive,
            timeout=70,
            label="remote heartbeat cleanup",
        )
        elapsed = round(time.monotonic() - started, 1)
        status = gateway_status(timeout=5)
        assert_that(
            status not in {200, 202},
            "gateway served success while remote upstream was down",
            status,
        )
    finally:
        os.kill(serve_pid, signal.SIGCONT)
    if expect_reconnect:
        state = wait_api(
            "/api/state",
            lambda value: value.get("remote")
            and value.get("runtime_id") != before_runtime,
            300,
            "fresh remote runtime after reconnect",
        )
        assert_that(
            state["runtime_id"] != before_runtime,
            "reconnect reused stale runtime",
            state,
        )
        record(
            receipt,
            "half-open SSH fails closed, heartbeat reaps the owned backend, and reconnect is fresh",
            {
                "serve_pid": serve_pid,
                "remote_host_pid": host_pid,
                "remote_backend_pid": backend_pid,
                "heartbeat_cleanup_seconds": elapsed,
                "gateway_status_while_down": status,
                "old_runtime": before_runtime,
                "new_runtime": state["runtime_id"],
            },
        )
    return host_pid, backend_pid


def require_safe_host(host: str) -> None:
    """Accept what Studio itself accepts: user@host or an ssh-config alias."""
    try:
        validate_host(host)
    except ValueError as error:
        raise AssertionError(f"{error}: {host!r}") from None


def main() -> None:
    global BASE
    assert_that(bool(HOST), "set SEEKNAL_STUDIO_V1_SSH_HOST to the SSH host", HOST)
    assert_that(PYTHON.is_file(), "managed runtime is missing", PYTHON)
    assert_that(shutil.which("agent-browser"), "agent-browser is missing")
    require_safe_host(HOST)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(8)
    remote_path = f"/tmp/seeknal-studio-v1-{time.strftime('%Y%m%d-%H%M%S')}-{token}"
    source_paths = tuple(
        dict.fromkeys(
            (
                *SERVER_FILES,
                "launch.py",
                "remote_gateway.py",
                "tests/studio_v1_ssh_e2e.py",
            )
        )
    )
    source_hashes = {name: sha256(ROOT / name) for name in source_paths}
    expected_bundle_digest = server_bundle()[0]
    receipt: dict[str, Any] = {
        "result": "running",
        "candidate": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "host": HOST,
        "remote_fixture": remote_path,
        "fixture": "DEMO_FILES plus one synthetic paid order and one lock probe",
        "provider_requests": 0,
        "source_hashes": source_hashes,
        "server_bundle_digest": expected_bundle_digest,
        "checks": [],
        "blockers": [],
    }
    launcher: subprocess.Popen[str] | None = None
    browser_daemon: subprocess.Popen[str] | None = None
    browser_socket_dir: Path | None = None
    remote_created = False
    owned_local_pids: set[int] = set()
    owned_remote_pids: set[int] = set()
    try:
        browser_socket_dir = Path(
            tempfile.mkdtemp(prefix="seeknal-studio-v1-browser-", dir="/tmp")
        )
        os.chmod(browser_socket_dir, 0o700)
        browser_daemon = start_browser_daemon(
            browser_socket_dir, browser_socket_dir / "daemon.log"
        )
        owned_local_pids.add(browser_daemon.pid)
        receipt["browser_daemon"] = {
            "pid": browser_daemon.pid,
            "session": SESSION,
            "socket_dir_mode": "0700",
        }
        print("PHASE owned browser daemon ready", flush=True)
        prerequisite = ssh(
            "python3 -c 'import json,sys; print(json.dumps({\"python\":sys.version_info[:2]}))'",
            timeout=20,
        )
        assert_that(
            prerequisite.returncode == 0,
            "SSH prerequisite check failed",
            prerequisite.stderr.decode(errors="replace")[-300:],
        )
        with tempfile.TemporaryDirectory(prefix="seeknal-studio-v1-ssh-") as temporary:
            scratch = Path(temporary).resolve()
            os.chmod(scratch, 0o700)
            local_project = scratch / "local-project"
            remote_source = scratch / "remote-source"
            make_fixture(local_project)
            make_fixture(remote_source)
            (local_project / "data" / "orders.csv").write_text(
                "\n".join(
                    (local_project / "data" / "orders.csv")
                    .read_text()
                    .splitlines()[:-1]
                )
                + "\n"
            )
            (local_project / "seeknal" / "transforms" / "lock_probe.py").unlink()
            upload_fixture(remote_source, remote_path)
            remote_created = True
            registry = scratch / "projects.json"
            port = free_port()
            BASE = f"http://127.0.0.1:{port}"
            environment = {
                key: value
                for key, value in os.environ.items()
                if key
                not in {
                    "PYTHONPATH",
                    "PYTHONHOME",
                    "VIRTUAL_ENV",
                    "__PYVENV_LAUNCHER__",
                    "ATLAS_API_URL",
                    "ATLAS_PORTAL_URL",
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "GOOGLE_API_KEY",
                    "GEMINI_API_KEY",
                }
            }
            environment.update(
                {
                    "BROWSER": "/usr/bin/true",
                    "PYTHONUNBUFFERED": "1",
                    "SEEKNAL_STUDIO_AGENT_MODE": "external",
                    "SEEKNAL_STUDIO_PROJECTS_FILE": trust_beforehand(registry, local_project),
                }
            )
            with LAUNCHER_LOG.open("w") as log:
                launcher = subprocess.Popen(
                    [
                        str(PYTHON),
                        str(ROOT / "launch.py"),
                        "--browser",
                        "--project",
                        str(local_project),
                        "--port",
                        str(port),
                    ],
                    cwd=ROOT,
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                )
            link = wait_for(
                lambda: read_access_link(LAUNCHER_LOG.read_text(errors="replace")),
                bool,
                timeout=120,
                label="launcher link",
            )
            ACCESS[TOKEN_HEADER] = link_secret(link)
            local_state = wait_api(
                "/api/state",
                lambda value: value.get("project_path") == str(local_project),
                60,
                "local fixture",
            )
            owned_local_pids.update(row["pid"] for row in descendants(launcher.pid))
            browser(["set", "viewport", "1584", "992"])
            browser(["open", link])
            wait_for(
                lambda: browser_eval("window.studio?.snapshot()"),
                lambda value: value and value.get("nodes") == 6,
                timeout=60,
                label="local browser",
            )

            no_token = dict(ACCESS)
            ACCESS.clear()
            missing_status = api("/api/state", expected_error=True)[0]
            ACCESS.update(no_token)
            wrong_status = api(
                "/api/state", expected_error=True, headers={TOKEN_HEADER: "wrong-token"}
            )[0]
            bad_status, bad_host = api(
                "/api/workspaces",
                {"name": "bad", "host": "-oProxyCommand=id", "path": "/tmp"},
                expected_error=True,
            )
            path_status, bad_path = api(
                "/api/workspaces",
                {"name": "bad-path", "host": HOST, "path": "/tmp"},
                expected_error=True,
            )
            assert_that(
                missing_status == wrong_status == 403
                and bad_status == path_status == 400,
                "negative controls did not fail closed",
                {
                    "missing": missing_status,
                    "wrong": wrong_status,
                    "host": bad_host,
                    "path": bad_path,
                },
            )
            record(
                receipt,
                "missing/wrong browser tokens and invalid SSH host/path fail closed",
                {
                    "missing_token": missing_status,
                    "wrong_token": wrong_status,
                    "invalid_host": bad_status,
                    "invalid_path": path_status,
                },
            )

            _, remote_saved = api(
                "/api/workspaces",
                {
                    "name": "Owned Studio v1 SSH fixture",
                    "host": HOST,
                    "path": remote_path,
                },
            )
            _, local_saved = api(
                "/api/workspaces",
                {"name": "Owned local fixture", "path": str(local_project)},
            )
            remote_entry = remote_saved["workspace"]
            local_entry = local_saved["workspace"]
            remote_state = switch_workspace(
                remote_entry["id"], "ssh", remote_entry["path"]
            )
            owned_local_pids.update(row["pid"] for row in descendants(launcher.pid))
            assert_gateway_graph(receipt, "initial SSH switch")
            reload_and_assert_project("ssh", remote_entry["path"])
            _, initial_remote_host, _ = remote_identity()
            owned_remote_pids.update(remote_closure(initial_remote_host))
            assert_backend_digest(expected_bundle_digest)
            assert_that(
                remote_state.get("seeknal_version") == "2.14.0",
                "remote runtime is not pinned Seeknal 2.14.0",
                remote_state.get("seeknal_version"),
            )
            bootstrap_markers = ssh_json(
                "import json,os,sys\nnames=['lock-probe-imported.marker','lock-probe-running.marker'];"
                "print(json.dumps({name:os.path.exists(os.path.join(sys.argv[1],name)) for name in names}))\n",
                remote_path,
            )
            assert_that(
                not any(bootstrap_markers.values()),
                "remote bootstrap imported Python transform",
                bootstrap_markers,
            )
            record(
                receipt,
                "actual SSH bootstrap uses the canonical owned fixture and pinned SDK",
                {
                    "project_path": remote_state["project_path"],
                    "seeknal_version": remote_state["seeknal_version"],
                    "runtime_id": remote_state["runtime_id"],
                },
            )
            verify_remote_ui(receipt)
            verify_remote_completion_vectors(receipt)
            verify_lint_worker_recovery(receipt)
            completion_latency(receipt)
            run_and_repl(receipt, remote_path)

            _, before_half_open_host, _ = remote_identity()
            owned_remote_pids.update(remote_closure(before_half_open_host))
            first_host, first_backend = half_open(
                launcher.pid, receipt, expect_reconnect=True
            )
            owned_local_pids.update(row["pid"] for row in descendants(launcher.pid))
            complete(
                "kind: transform\nname: x\ninputs: []\ntransform: |\n  SELECT 1\n",
                "SELECT",
                version=301,
            )
            status, warmed_repl = api("/api/repl/start", {})
            assert_that(status == 202, "post-reconnect REPL warmup failed", warmed_repl)
            wait_api(
                "/api/repl/status",
                lambda value: value.get("ready") is True,
                180,
                "post-reconnect REPL",
            )
            _, switched_host, _ = remote_identity()
            switched_closure = remote_closure(switched_host)
            owned_remote_pids.update(switched_closure)
            assert_that(
                len(switched_closure) >= 4,
                "post-reconnect remote worker closure is incomplete",
                switched_closure,
            )
            local_after = switch_workspace(
                local_entry["id"], "local", str(local_project), timeout=180
            )
            reload_and_assert_project("local", str(local_project))
            for pid in switched_closure:
                wait_for(
                    lambda pid=pid: remote_alive(pid),
                    lambda alive: not alive,
                    timeout=30,
                    label=f"switched remote PID {pid} cleanup",
                )
            assert_that(
                not remote_alive(first_host) and not remote_alive(first_backend),
                "pre-reconnect remote processes unexpectedly survived",
            )
            _, local_run = api("/api/jobs", {"action": "run"})
            local_job = wait_job(local_run["id"], 240)
            assert_that(
                local_job["status"] == "succeeded",
                "local isolation run failed",
                local_job["status"],
            )
            _, repl_started = api("/api/repl/start", {})
            assert_that(repl_started is not None, "local REPL start failed")
            wait_api(
                "/api/repl/status",
                lambda value: value.get("ready") is True,
                120,
                "local REPL",
            )
            _, query = api(
                "/api/repl/query", {"sql": "SELECT COUNT(*) AS n FROM orders"}
            )
            local_result = wait_api(
                f"/api/repl/query?id={quote(query['query_id'])}",
                lambda value: value.get("status") in TERMINAL,
                120,
                "local count",
            )
            local_row = local_result["rows"][0]
            local_count = int(
                local_row[0]
                if isinstance(local_row, list)
                else next(iter(local_row.values()))
            )
            assert_that(
                local_count == 6, "local REPL leaked remote state", local_result
            )
            record(
                receipt,
                "switching local reaps the owned remote workers and restores local project isolation",
                {
                    "project_path": local_after["project_path"],
                    "local_source_orders": local_count,
                },
            )

            switch_workspace(remote_entry["id"], "ssh", remote_entry["path"])
            owned_local_pids.update(row["pid"] for row in descendants(launcher.pid))
            assert_gateway_graph(receipt, "reopened SSH switch")
            reload_and_assert_project("ssh", remote_entry["path"])
            _, before_second_half_open_host, _ = remote_identity()
            owned_remote_pids.update(remote_closure(before_second_half_open_host))
            second_host, second_backend = half_open(
                launcher.pid, receipt, expect_reconnect=False
            )
            owned_remote_pids.update({second_host, second_backend})
            fallback = wait_api(
                "/api/state",
                lambda value: value.get("project_path") == str(local_project)
                and not value.get("remote"),
                180,
                "local fallback after repeated loss",
            )
            reload_and_assert_project("local", str(local_project))
            wait_for(
                lambda: remote_alive(second_host),
                lambda alive: not alive,
                timeout=30,
                label="second remote host cleanup",
            )
            assert_that(
                not remote_alive(second_backend),
                "second remote backend survived failed reconnect fallback",
            )
            record(
                receipt,
                "a repeated SSH loss inside the reconnect window fails back to the last local project",
                {
                    "project_path": fallback["project_path"],
                    "second_remote_host_pid": second_host,
                    "second_remote_backend_pid": second_backend,
                },
            )
            if receipt["blockers"]:
                raise AssertionError(
                    "release blockers: "
                    + "; ".join(item["name"] for item in receipt["blockers"])
                )
            receipt.update(
                {"result": "passed", "local_runtime_id": local_state["runtime_id"]}
            )
    except Exception as error:
        receipt.update(
            {"result": "failed", "failure": f"{type(error).__name__}: {error}"}
        )
        raise
    finally:
        try:
            browser(["close"], timeout=10)
        except (
            AssertionError,
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
        ):
            pass
        if browser_daemon is not None and browser_daemon.poll() is None:
            browser_daemon.terminate()
            try:
                browser_daemon.wait(timeout=15)
            except subprocess.TimeoutExpired:
                browser_daemon.kill()
                browser_daemon.wait(timeout=5)
        if browser_socket_dir is not None:
            shutil.rmtree(browser_socket_dir, ignore_errors=True)
        if launcher is not None and launcher.poll() is None:
            owned_local_pids.update(row["pid"] for row in descendants(launcher.pid))
            try:
                _, current_remote_host, _ = remote_identity()
                owned_remote_pids.update(remote_closure(current_remote_host))
            except (AssertionError, OSError, ValueError):
                pass
            os.killpg(launcher.pid, signal.SIGTERM)
            try:
                launcher.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(launcher.pid, signal.SIGKILL)
                launcher.wait(timeout=10)
        try:
            wait_for(
                lambda: {row["pid"] for row in local_processes()},
                lambda remaining: all(pid not in remaining for pid in owned_local_pids),
                timeout=30,
                label="all owned local processes to exit",
            )
            receipt["owned_local_pids_reaped"] = True
        except AssertionError:
            receipt["owned_local_pids_reaped"] = False
        remote_cleanup_confirmed = True
        for pid in owned_remote_pids:
            try:
                wait_for(
                    lambda pid=pid: remote_alive(pid),
                    lambda alive: not alive,
                    timeout=45,
                    label=f"owned remote PID {pid} to exit",
                )
            except (AssertionError, OSError, subprocess.SubprocessError):
                remote_cleanup_confirmed = False
        receipt["owned_remote_pids_reaped"] = remote_cleanup_confirmed
        if (
            remote_created
            and receipt["owned_local_pids_reaped"]
            and remote_cleanup_confirmed
        ):
            try:
                receipt["exact_remote_fixture_removed"] = cleanup_remote(remote_path)
            except Exception as error:
                receipt["exact_remote_fixture_removed"] = False
                receipt["cleanup_error"] = f"{type(error).__name__}: {error}"
        elif remote_created:
            receipt["exact_remote_fixture_removed"] = False
            receipt["cleanup_error"] = (
                "fixture preserved because owned-process cleanup was not confirmed"
            )
        if (
            not receipt.get("owned_local_pids_reaped")
            or not receipt.get("owned_remote_pids_reaped")
            or (remote_created and not receipt.get("exact_remote_fixture_removed"))
        ):
            receipt["result"] = "failed"
            receipt.setdefault("failure", "owned cleanup did not complete")
        ending_hashes = {name: sha256(ROOT / name) for name in source_paths}
        receipt["source_stable"] = ending_hashes == source_hashes
        if not receipt["source_stable"]:
            receipt["result"] = "failed"
            receipt.setdefault(
                "failure", "candidate sources changed during SSH acceptance"
            )
        receipt["preserved_remote_caches"] = [
            "~/.cache/seeknal-studio/server",
            "~/.cache/seeknal-studio/runtimes",
        ]
        receipt_text = json.dumps(receipt, indent=2) + "\n"
        if ACCESS:
            secret = ACCESS[TOKEN_HEADER]
            receipt_text = receipt_text.replace(secret, "[REDACTED]")
            log_text = LAUNCHER_LOG.read_text(errors="replace").replace(
                secret, "[REDACTED]"
            )
            LAUNCHER_LOG.write_text(log_text)
            assert_that(
                secret not in receipt_text + log_text,
                "browser secret remained after evidence sanitization",
            )
        RECEIPT.write_text(receipt_text)
    print(redact(json.dumps(receipt, indent=2)))
    assert_that(
        receipt.get("result") == "passed",
        "SSH acceptance did not pass",
        receipt.get("failure"),
    )


if __name__ == "__main__":
    main()
