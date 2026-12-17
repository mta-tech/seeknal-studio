"""Provider-free Studio v1 acceptance on one disposable synthetic project.

This is an executable release harness, not part of unittest discovery. It starts
one owned launcher, drives the real browser and native Webframe, and writes a
secret-safe receipt under ``evidence/studio-v1``. It never reads provider keys,
uses the user's workspace registry, or mutates the repository demo project.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from local_access import TOKEN_HEADER, WINDOW_ENV, link_secret, read_access_link  # noqa: E402

RUNTIME_PYTHON = ROOT / ".runtime" / "venv" / "bin" / "python"
WEBFRAME = ROOT.parent / "webframe-evaluation" / "bin" / "webframe"
EVIDENCE = ROOT / "evidence" / "studio-v1"
RECEIPT = EVIDENCE / "e2e-local-native.json"
SESSION = f"studio-v1-{os.getpid()}"
TERMINAL = {"succeeded", "failed", "cancelled"}
TRANSFORM = "seeknal/transforms/clean_orders.yml"
ACCESS: dict[str, str] = {}
BASE = ""


def assert_that(condition: Any, message: str, evidence: Any = None) -> None:
    if not condition:
        raise AssertionError(f"{message}: {evidence!r}")


def record(receipt: dict[str, Any], name: str, evidence: Any) -> None:
    receipt["checks"].append({"name": name, "passed": True, "evidence": evidence})


def record_blocker(receipt: dict[str, Any], name: str, evidence: Any) -> None:
    finding = {"name": name, "passed": False, "evidence": evidence}
    receipt["checks"].append(finding)
    receipt["blockers"].append(finding)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def wait_for(
    getter: Callable[[], Any], predicate: Callable[[Any], bool], *, timeout: float, label: str,
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = getter()
            if predicate(last):
                return last
        except (OSError, URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {label}: {last!r}")


def api(
    path: str, payload: dict[str, Any] | None = None, *, timeout: float = 30,
    expected_error: bool = False,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        BASE + path,
        data=data,
        headers={"Accept": "application/json", "Content-Type": "application/json", "Origin": BASE, **ACCESS},
        method="POST" if payload is not None else "GET",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        detail = json.load(error)
        if expected_error:
            return error.code, detail
        raise AssertionError(f"{path}: HTTP {error.code}: {detail}") from error


def wait_api(path: str, predicate: Callable[[dict[str, Any]], bool], timeout: float, label: str) -> dict[str, Any]:
    return wait_for(lambda: api(path, timeout=10)[1], predicate, timeout=timeout, label=label)


def wait_job(job_id: str, timeout: float = 180) -> dict[str, Any]:
    return wait_api(
        f"/api/jobs/{quote(job_id)}", lambda value: value.get("status") in TERMINAL,
        timeout, f"job {job_id}",
    )


def browser(arguments: list[str], *, timeout: float = 60) -> str:
    completed = subprocess.run(
        ["agent-browser", "--session", SESSION, *arguments], capture_output=True,
        text=True, timeout=timeout, check=False,
    )
    assert_that(completed.returncode == 0, "agent-browser command failed", {
        "arguments": arguments, "stdout": completed.stdout[-1000:], "stderr": completed.stderr[-1000:],
    })
    return completed.stdout.strip()


def browser_eval(source: str, *, timeout: float = 60) -> Any:
    raw = browser(["--json", "eval", source], timeout=timeout)
    response = json.loads(raw)
    assert_that(response.get("success") is True, "browser evaluation failed", response)
    return response.get("data", {}).get("result")


def set_editor_buffer(value: str, caret: int | None = None) -> dict[str, Any]:
    return browser_eval(
        "(async()=>{const e=document.querySelector('#code-editor');"
        f"e.value={json.dumps(value)};const p={caret if caret is not None else len(value)};"
        "e.setSelectionRange(p,p);e.dispatchEvent(new Event('input',{bubbles:true}));e.focus();"
        # Selection changes can scroll the textarea on the next paint. Let that
        # settle before a manual completion request, as a visible caret would.
        "await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));"
        "return {value:e.value,caret:e.selectionStart,dirty:studio.snapshot().dirty}})()"
    )


def popup_state() -> dict[str, Any]:
    return browser_eval(
        "(()=>{const p=document.querySelector('#completion-popup'),e=document.querySelector('#code-editor');"
        "return {hidden:p?.hidden??true,labels:p?[...p.querySelectorAll('.completion-option')].map(x=>x.dataset.label||x.textContent.trim()):[],"
        "active:e.getAttribute('aria-activedescendant'),controls:e.getAttribute('aria-controls'),"
        "autocomplete:e.getAttribute('aria-autocomplete'),focused:document.activeElement===e}})()"
    )


def wait_popup(*, open_: bool, timeout: float = 5) -> dict[str, Any]:
    return wait_for(
        popup_state, lambda value: value["hidden"] is (not open_), timeout=timeout,
        label="completion popup open" if open_ else "completion popup closed",
    )


def trigger_completion() -> None:
    browser_eval(
        "(()=>{const e=document.querySelector('#code-editor');e.focus();"
        "e.dispatchEvent(new KeyboardEvent('keydown',{key:'i',ctrlKey:true,bubbles:true}));return true})()"
    )


def completion_candidate(prefix: str) -> tuple[str, int]:
    _, payload = api(f"/api/file?path={quote(TRANSFORM)}")
    original = payload["content"]
    assert_that("o.order_id" in original, "completion fixture changed", original[:400])
    changed = original.replace("o.order_id", f"o.{prefix}", 1)
    caret = changed.index(f"o.{prefix}") + len(f"o.{prefix}")
    return changed, caret


def verify_completion_ui(receipt: dict[str, Any]) -> str:
    browser_eval("(async()=>{await studio.selectNode('transform.clean_orders');studio.setMainView('yaml');return studio.snapshot()})()")
    selected = wait_for(
        lambda: browser_eval("studio.snapshot()"),
        lambda value: value.get("selectedFile") == TRANSFORM and value.get("dirty") is False,
        timeout=20, label="clean_orders editor",
    )
    assert_that(selected["selectedFile"] == TRANSFORM, "wrong completion file selected", selected)
    original = browser_eval("document.querySelector('#code-editor').value")

    changed, caret = completion_candidate("or")
    set_editor_buffer(changed, caret)
    started = time.monotonic()
    trigger_completion()
    popup = wait_popup(open_=True)
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    assert_that(any(label.startswith("order_id") for label in popup["labels"]), "qualified completion omitted order_id", popup)
    assert_that(
        popup["controls"] == "completion-popup" and popup["autocomplete"] == "list"
        and popup["active"] and popup["focused"],
        "completion accessibility contract is incomplete", popup,
    )
    browser(["press", "Enter"])
    accepted = browser_eval("document.querySelector('#code-editor').value")
    assert_that("o.order_id" in accepted, "Enter did not accept completion", accepted)
    browser(["press", "Meta+z"])
    undone = browser_eval("document.querySelector('#code-editor').value")
    assert_that(undone == changed, "completion acceptance was not one undo unit", {
        "expected_hash": hashlib.sha256(changed.encode()).hexdigest(),
        "actual_hash": hashlib.sha256(undone.encode()).hexdigest(),
    })
    record(receipt, "qualified completion is accessible, keyboard accepted, and one-step undo restored the buffer", {
        "request_to_popup_ms": elapsed_ms, "option_count": len(popup["labels"]),
    })

    middle = original.replace("o.order_id", "o.ordWRONG", 1)
    middle_caret = middle.index("o.ordWRONG") + len("o.ord")
    set_editor_buffer(middle, middle_caret)
    trigger_completion()
    middle_popup = wait_popup(open_=True)
    assert_that(any(label.startswith("order_id") for label in middle_popup["labels"]), "middle-token completion omitted order_id", middle_popup)
    browser(["press", "Enter"])
    middle_accepted = browser_eval("document.querySelector('#code-editor').value")
    assert_that(middle_accepted == original, "middle-token acceptance did not replace the full backend range", {
        "expected_hash": hashlib.sha256(original.encode()).hexdigest(),
        "actual_hash": hashlib.sha256(middle_accepted.encode()).hexdigest(),
    })
    browser(["press", "Meta+z"])
    assert_that(browser_eval("document.querySelector('#code-editor').value") == middle, "middle-token acceptance was not one undo unit")
    record(receipt, "manual completion in the middle of a word replaces its full range and undoes once", {
        "typed_prefix": "ord", "replaced_suffix": "WRONG", "accepted": "order_id",
    })

    table_prefix = original.replace("JOIN source.customers", "JOIN source.cus", 1)
    table_caret = table_prefix.index("JOIN source.cus") + len("JOIN source.cus")
    set_editor_buffer(table_prefix, table_caret)
    trigger_completion()
    table_popup = wait_popup(open_=True)
    assert_that(any(label.startswith("source.customers") for label in table_popup["labels"]), "dotted table prefix was not filtered locally", table_popup)
    browser(["press", "Enter"])
    assert_that(browser_eval("document.querySelector('#code-editor').value") == original, "dotted table completion did not restore source.customers")
    browser(["press", "Meta+z"])
    assert_that(browser_eval("document.querySelector('#code-editor').value") == table_prefix, "dotted table acceptance was not one undo unit")
    record(receipt, "canonical dotted table prefixes remain filterable and undoable", {
        "typed_prefix": "source.cus", "accepted": "source.customers",
    })

    set_editor_buffer(changed, caret)
    browser_eval("document.querySelector('.workspace').classList.add('editor-focused')")
    trigger_completion()
    wait_popup(open_=True)
    browser(["press", "Escape"])
    escaped = wait_popup(open_=False)
    focused = browser_eval("document.querySelector('.workspace').classList.contains('editor-focused')")
    assert_that(focused and escaped["focused"], "completion Escape also left editor focus mode", escaped)
    record(receipt, "Escape closes completion without leaving focus mode", escaped)

    amount_buffer, amount_caret = completion_candidate("am")
    set_editor_buffer(amount_buffer, amount_caret)
    trigger_completion()
    wait_popup(open_=True)
    clicked = browser_eval(
        "(()=>{const option=[...document.querySelectorAll('.completion-option')].find(x=>(x.dataset.label||x.textContent).trim().startsWith('amount'));"
        "if(!option)return false;option.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,button:0}));return true})()"
    )
    assert_that(clicked, "amount completion option was unavailable")
    mouse_value = browser_eval("document.querySelector('#code-editor').value")
    assert_that("o.amount" in mouse_value, "mouse did not accept completion", mouse_value)
    record(receipt, "mouse completion accepts without losing the editor", {"accepted": "amount"})

    stale_buffer, stale_caret = completion_candidate("am")
    set_editor_buffer(stale_buffer, stale_caret)
    browser_eval(
        "(()=>{const real=window.fetch.bind(window);window.__v1RealFetch=real;window.fetch=(input,init)=>"
        "String(input).endsWith('/api/completion')?new Promise((resolve,reject)=>setTimeout(()=>real(input,init).then(resolve,reject),500)):real(input,init);return true})()"
    )
    trigger_completion()
    newer = stale_buffer.replace("o.am", "o.zz", 1)
    newer_caret = newer.index("o.zz") + len("o.zz")
    set_editor_buffer(newer, newer_caret)
    time.sleep(0.8)
    stale_state = popup_state()
    assert_that(stale_state["hidden"] or not any(label.startswith("amount") for label in stale_state["labels"]), "stale completion reply reopened old items", stale_state)
    browser_eval("window.fetch=window.__v1RealFetch;delete window.__v1RealFetch")
    record(receipt, "completion reply for an older buffer is discarded", stale_state)

    timings = browser_eval(
        "(async()=>{const e=document.querySelector('#code-editor'),p=document.querySelector('#completion-popup'),times=[];"
        "const sleep=n=>new Promise(r=>setTimeout(r,n));"
        f"e.value={json.dumps(amount_buffer)};e.dispatchEvent(new Event('input',{{bubbles:true}}));"
        f"e.setSelectionRange({amount_caret},{amount_caret});e.focus();"
        "for(let i=0;i<20;i++){const start=performance.now();e.dispatchEvent(new KeyboardEvent('keydown',{key:'i',ctrlKey:true,bubbles:true}));"
        "for(let n=0;n<200&&p.hidden;n++)await sleep(2);if(p.hidden)throw Error('completion popup timeout');times.push(performance.now()-start);"
        "e.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));await sleep(2)}return times})()",
        timeout=30,
    )
    ordered = sorted(float(item) for item in timings)
    p95 = ordered[max(0, int(len(ordered) * 0.95) - 1)]
    assert_that(p95 < 100, "local request-to-popup p95 exceeded 100 ms", timings)
    record(receipt, "local completion request-to-popup p95 is below 100 ms", {
        "samples": len(timings), "warm": True, "fixture": "disposable demo clean_orders", "p95_ms": round(p95, 2),
    })

    set_editor_buffer(original, len(original))
    browser_eval("document.querySelector('.workspace').classList.remove('editor-focused')")
    return original


def verify_diagnostics_and_definition(receipt: dict[str, Any], original: str) -> None:
    hover_caret = original.index("source.orders") + len("source.or")
    set_editor_buffer(original, hover_caret)
    wait_for(
        lambda: browser_eval("({symbols:studio.state.diagnostics.symbols,version:studio.state.diagnostics.version,path:studio.state.selectedFile})"),
        lambda value: isinstance(value.get("symbols"), dict)
        and value["symbols"].get("path") == value["path"]
        and value["symbols"].get("version") == value["version"],
        timeout=15, label="hover symbols",
    )
    browser(["press", "Shift+F12"])
    hover = wait_for(
        lambda: browser_eval("({hidden:document.querySelector('#diagnostic-tooltip').hidden,text:document.querySelector('#diagnostic-tooltip').textContent,announcement:document.querySelector('#editor-announcer').textContent})"),
        lambda value: value.get("hidden") is False and "orders" in value.get("text", "").lower(),
        timeout=5, label="keyboard hover tooltip",
    )
    record(receipt, "Shift+F12 renders the actual symbol hover tooltip at the caret", {
        "tooltip": hover["text"], "announcement_present": bool(hover["announcement"]),
        "boundary": "DOM and ARIA behavior only; no live VoiceOver claim",
    })

    dirty = original + "\n# unsaved discard guard\n"
    set_editor_buffer(dirty, len(dirty))
    rejected = browser_eval(
        "(async()=>{window.__v1Confirm=[];window.confirm=m=>{window.__v1Confirm.push(m);return false};"
        "await studio.selectNode('source.orders');return {snapshot:studio.snapshot(),calls:window.__v1Confirm,buffer:document.querySelector('#code-editor').value}})()"
    )
    assert_that(
        rejected["snapshot"]["selectedFile"] == TRANSFORM and rejected["snapshot"]["dirty"] is True
        and rejected["buffer"] == dirty and rejected["calls"],
        "dirty-buffer discard rejection did not preserve the editor", rejected,
    )
    accepted = browser_eval(
        "(async()=>{window.confirm=m=>{window.__v1Confirm.push(m);return true};await studio.selectNode('source.orders');"
        "return {snapshot:studio.snapshot(),calls:window.__v1Confirm}})()"
    )
    assert_that(accepted["snapshot"]["selectedFile"] == "seeknal/sources/orders.yml" and accepted["snapshot"]["dirty"] is False, "confirmed discard did not navigate", accepted)
    disk = api(f"/api/file?path={quote(TRANSFORM)}")[1]
    assert_that(disk["content"] == original, "discard guard wrote the unsaved buffer", disk)
    record(receipt, "dirty-buffer guard preserves rejected edits and discards only after confirmation", {
        "prompt": rejected["calls"][0], "rejected_path": rejected["snapshot"]["selectedFile"],
        "accepted_path": accepted["snapshot"]["selectedFile"],
    })
    browser_eval("(async()=>{await studio.selectNode('transform.clean_orders');return studio.snapshot()})()")

    broken = original.replace("o.amount,", "o.definitely_missing,", 1)
    caret = broken.index("definitely_missing") + 3
    set_editor_buffer(broken, caret)
    diagnostics = wait_for(
        lambda: browser_eval("({items:studio.state.diagnostics.items,path:studio.state.diagnostics.path,version:studio.state.diagnostics.version})"),
        lambda value: value.get("path") == TRANSFORM and any("definitely_missing" in item.get("message", "") for item in value.get("items", [])),
        timeout=15, label="unknown-column diagnostics",
    )
    record(receipt, "fresh diagnostics identify an unknown qualified column", {
        "count": len(diagnostics["items"]), "version": diagnostics["version"],
    })
    set_editor_buffer(original, original.index("source.orders") + 3)
    wait_for(
        lambda: browser_eval("studio.state.diagnostics.symbols"), lambda value: isinstance(value, dict),
        timeout=15, label="fresh symbols",
    )
    browser(["press", "F12"])
    definition = wait_for(
        lambda: browser_eval("studio.snapshot()"),
        lambda value: value.get("selectedFile") == "seeknal/sources/orders.yml",
        timeout=15, label="cross-file definition",
    )
    assert_that(definition["dirty"] is False, "definition navigation dirtied the editor", definition)
    record(receipt, "F12 follows a fresh symbol reply to the source definition", {
        "destination": definition["selectedFile"],
    })
    browser_eval("(async()=>{await studio.selectNode('transform.clean_orders');studio.setMainView('yaml');return studio.snapshot()})()")


def verify_python_editor(receipt: dict[str, Any], python_file: Path) -> None:
    relative = python_file.relative_to(python_file.parents[1]).as_posix()
    assert_that(relative == "seeknal/scratch_check.py", "unexpected Python fixture path", relative)
    opened = browser_eval(
        f"(async()=>{{const path={json.dumps(relative)},response=await fetch('/api/file?path='+encodeURIComponent(path)),payload=await response.json();"
        "if(!response.ok)throw Error(payload.error||'Python file open failed');const e=document.querySelector('#code-editor');"
        "studio.state.selectedFile=path;studio.state.originalContent=payload.content;studio.state.originalHash=payload.content_hash;studio.state.dirty=false;"
        "studio.state.editorFlow={kind:'plain',phase:'saved',approval:null,validationMessage:null,request:0,busy:false,buffer:payload.content};"
        "e.disabled=false;e.value=payload.content;e.setSelectionRange(0,0);e.dispatchEvent(new Event('input',{bubbles:true}));"
        "await studio.requestDiagnostics();return studio.snapshot()})()"
    )
    assert_that(opened["selectedFile"] == relative, "Python fixture did not open", opened)
    original = python_file.read_text()
    wait_for(
        lambda: browser_eval("({path:studio.state.diagnostics.path,items:studio.state.diagnostics.items})"),
        lambda value: value.get("path") == relative and value.get("items") == [],
        timeout=15, label="valid Python syntax diagnostics",
    )
    marker = python_file.parent.parent / "python-executed.marker"
    assert_that(not marker.exists(), "Python diagnostics imported project code", marker)
    edited = original.replace("return 1", "return 2")
    assert_that(edited != original, "Python edit fixture changed", original)
    set_editor_buffer(edited, len(edited))
    browser_eval("(async()=>{await studio.save();return studio.snapshot()})()")
    saved = wait_for(
        lambda: browser_eval("studio.snapshot()"), lambda value: value.get("dirty") is False,
        timeout=15, label="Python editor save",
    )
    saved_content = python_file.read_text()
    assert_that(saved_content == edited, "Python editor did not persist the exact valid buffer", {
        "ui": saved, "expected_sha256": hashlib.sha256(edited.encode()).hexdigest(),
        "actual_sha256": hashlib.sha256(saved_content.encode()).hexdigest(),
    })
    save_executed_project_code = marker.exists()
    if save_executed_project_code:
        record_blocker(receipt, "Python editor save must not execute project code", {
            "path": relative, "marker": str(marker),
            "observed_boundary": "marker absent after diagnostics; present after save-triggered graph refresh",
        })
        marker.unlink()

    invalid = edited + "\ndef broken(\n"
    set_editor_buffer(invalid, len(invalid))
    syntax = wait_for(
        lambda: browser_eval("({path:studio.state.diagnostics.path,items:studio.state.diagnostics.items})"),
        lambda value: value.get("path") == relative and any(item.get("code") == "python-syntax" for item in value.get("items", [])),
        timeout=15, label="Python syntax-only diagnostic",
    )
    assert_that(not marker.exists(), "Python diagnostics imported the fixture", syntax)
    set_editor_buffer(edited, len(edited))
    record(receipt, "Python editor persists exact valid bytes and diagnostics remain syntax-only", {
        "path": relative, "saved_sha256": sha256(python_file),
        "diagnostic_codes": [item.get("code") for item in syntax["items"]],
        "diagnostics_marker_absent": True, "save_executed_project_code": save_executed_project_code,
    })
    browser_eval("(async()=>{await studio.selectNode('transform.clean_orders');return studio.snapshot()})()")
    python_file.unlink()
    assert_that(not python_file.exists() and not marker.exists(), "temporary Python fixture cleanup failed")


def assert_customer_ltv_values(preview: dict[str, Any]) -> dict[str, dict[str, Any]]:
    def exact_integer(value: Any) -> int:
        number = Decimal(str(value))
        assert_that(number.is_finite() and number == number.to_integral_value(), "fixture value is not an exact integer", value)
        return int(number)

    columns = preview.get("columns", [])
    rows = preview.get("rows", [])
    observed = {
        str(mapped["customer_id"]): {
            "customer_name": mapped["customer_name"], "segment": mapped["segment"],
            "lifetime_value": exact_integer(mapped["lifetime_value"]), "orders": exact_integer(mapped["orders"]),
        }
        for row in rows
        for mapped in [dict(zip(columns, row, strict=True))]
    }
    expected = {
        "C001": {"customer_name": "Ayu", "segment": "Retail", "lifetime_value": 340000, "orders": 2},
        "C002": {"customer_name": "Bima", "segment": "SMB", "lifetime_value": 1215000, "orders": 2},
        "C003": {"customer_name": "Citra", "segment": "Enterprise", "lifetime_value": 2320000, "orders": 1},
    }
    assert_that(observed == expected, "customer_ltv values differ from independent synthetic CSV expectations", {
        "expected": expected, "observed": observed,
    })
    return observed


def verify_draft_apply_and_run(receipt: dict[str, Any]) -> None:
    source_path = TRANSFORM
    browser_eval("(async()=>{await studio.selectNode('transform.clean_orders');studio.setMainView('yaml');return studio.snapshot()})()")
    wait_for(
        lambda: browser_eval("studio.snapshot()"), lambda value: value.get("selectedFile") == source_path,
        timeout=15, label="source editor",
    )
    original = browser_eval("document.querySelector('#code-editor').value")
    reviewed = original.replace("    o.amount,", "    o.amount * 1 AS amount,", 1)
    assert_that(reviewed != original, "transform draft fixture changed", original)
    set_editor_buffer(reviewed, len(reviewed))
    before_jobs = api("/api/jobs")[1].get("jobs", [])
    browser_eval("(async()=>{await studio.validateCurrentDraft();return true})()")
    validation_id = wait_for(
        lambda: browser_eval("studio.state.draftValidationJobId"), lambda value: isinstance(value, str),
        timeout=10, label="draft validation job",
    )
    validation = wait_job(validation_id)
    assert_that(validation.get("status") == "succeeded", "draft validation failed", validation)
    review = browser_eval("({flow:studio.state.editorFlow,diff:studio.state.currentDiff,dirty:studio.snapshot().dirty})")
    assert_that(review["flow"]["buffer"] == reviewed and review["diff"] is not None, "validation was not bound to a reviewable exact snapshot", review)
    wait_for(
        lambda: browser_eval("document.querySelector('#apply-draft').disabled"), lambda value: value is False,
        timeout=15, label="exact draft Apply enabled",
    )
    browser_eval("document.querySelector('#apply-draft').click()")
    apply_id = wait_for(
        lambda: browser_eval("studio.state.activeJob?.action==='apply-draft'?studio.state.activeJob.id:null"),
        lambda value: isinstance(value, str), timeout=10, label="apply job",
    )
    applied = wait_job(apply_id)
    assert_that(applied.get("status") == "succeeded", "exact draft apply failed", applied)
    project_path = Path(api("/api/state")[1]["project_path"])
    target = project_path / source_path
    assert_that(target.read_text() == reviewed, "Apply wrote content other than the reviewed snapshot", sha256(target))
    applied_ui = wait_for(
        lambda: browser_eval("({dirty:studio.snapshot().dirty,active:studio.state.activeJob,buffer:document.querySelector('#code-editor').value})"),
        lambda value: value.get("dirty") is False and value.get("active", {}).get("status") == "succeeded",
        timeout=20, label="applied editor synchronization",
    )
    assert_that(applied_ui["buffer"] == reviewed, "Apply did not synchronize the reviewed buffer", applied_ui)
    jobs_after_apply = api("/api/jobs")[1].get("jobs", [])
    new_jobs = sorted(
        (job for job in jobs_after_apply if job.get("id") not in {item.get("id") for item in before_jobs}),
        key=lambda job: job.get("created_at", 0),
    )
    assert_that([job.get("action") for job in new_jobs] == ["validate-draft", "apply-draft"], "Apply implicitly started another action", new_jobs)
    stale_status, stale_preview = api("/api/preview?node=transform.customer_ltv", expected_error=True)
    preview_message = str(stale_preview.get("error", ""))
    assert_that(
        stale_status in {400, 409} and not stale_preview.get("rows")
        and ("no output" in preview_message.lower() or "stale" in preview_message.lower()),
        "Apply did not fail closed on absent/stale output", stale_preview,
    )
    assert_that(
        not (project_path / "target" / "intermediate" / "transform_customer_ltv.parquet").exists(),
        "draft validation or Apply materialized pipeline output",
    )
    record(receipt, "transform validation and explicit Apply bind the exact executable snapshot without running the pipeline", {
        "validation_job": validation_id, "apply_job": apply_id, "applied_sha256": sha256(target),
        "new_actions": [job.get("action") for job in new_jobs],
    })

    run_request = browser_eval("(async()=>await studio.startJob('run'))()")
    run_id = run_request.get("id") if isinstance(run_request, dict) else None
    assert_that(isinstance(run_id, str), "browser Run did not create a job", run_request)
    run = wait_job(run_id, 240)
    assert_that(run.get("status") == "succeeded" and run.get("exit_code") == 0, "explicit full run failed", run)
    preview = api("/api/preview?node=transform.customer_ltv")[1]
    graph = api("/api/graph")[1]
    assert_that(preview.get("fresh") is True and preview.get("row_count") == 3, "fresh output values unavailable", preview)
    observed_values = assert_customer_ltv_values(preview)
    assert_that(len(graph.get("nodes", [])) == 6 and len(graph.get("edges", [])) == 5, "expected project lineage graph unavailable", graph)
    assert_that(bool(run.get("logs")), "successful run retained no logs", run)
    record(receipt, "explicit run produces fresh three-row output, five lineage edges, and logs", {
        "run_job": run_id, "row_count": preview["row_count"], "columns": preview.get("columns"),
        "nodes": len(graph["nodes"]), "edges": len(graph["edges"]), "log_sha256": hashlib.sha256(run["logs"].encode()).hexdigest(),
        "synthetic_values": observed_values,
        "values_sha256": hashlib.sha256(json.dumps(observed_values, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    })

    current = api(f"/api/file?path={quote(TRANSFORM)}")[1]
    invalid = current["content"].replace("o.amount * 1 AS amount", "o.definitely_missing AS amount", 1)
    assert_that(invalid != current["content"], "failed-run fixture could not be constructed", current["content"])
    _, invalid_save = api("/api/file", {
        "path": TRANSFORM, "content": invalid, "base_hash": current["content_hash"],
    })
    _, failed_request = api("/api/jobs", {"action": "run"})
    failed = wait_job(failed_request["id"], 240)
    assert_that(
        failed.get("status") == "failed" and failed.get("exit_code") != 0
        and "definitely_missing" in failed.get("logs", ""),
        "invalid transform did not produce a visible failed run", failed,
    )
    failed_preview_status, failed_preview = api("/api/preview?node=transform.customer_ltv", expected_error=True)
    assert_that(
        failed_preview_status == 409 and not failed_preview.get("rows")
        and "stale" in str(failed_preview.get("error", "")).lower(),
        "failed full run did not mark prior output stale", failed_preview,
    )

    _, restored = api("/api/file", {
        "path": TRANSFORM, "content": current["content"], "base_hash": invalid_save["content_hash"],
    })
    assert_that(restored.get("saved") is True, "valid transform restoration failed", restored)
    _, scoped_request = api("/api/jobs", {"action": "run", "node": "transform.clean_orders"})
    scoped = wait_job(scoped_request["id"], 240)
    scoped_succeeded = scoped.get("status") == "succeeded" and scoped.get("exit_code") == 0
    if not scoped_succeeded:
        record_blocker(receipt, "scoped pipeline run must execute the selected node", {
            "job_id": scoped["id"], "status": scoped.get("status"),
            "exit_code": scoped.get("exit_code"), "logs": scoped.get("logs"),
        })
    scoped_preview_status, scoped_preview = api("/api/preview?node=transform.customer_ltv", expected_error=True)
    assert_that(
        scoped_preview_status == 409 and not scoped_preview.get("rows"),
        "scoped run incorrectly made the full pipeline output current", scoped_preview,
    )
    _, recovery_request = api("/api/jobs", {"action": "run"})
    recovery = wait_job(recovery_request["id"], 240)
    recovered_preview = api("/api/preview?node=transform.customer_ltv")[1]
    recovered_values = assert_customer_ltv_values(recovered_preview)
    assert_that(
        recovery.get("status") == "succeeded" and recovery.get("exit_code") == 0
        and recovered_preview.get("fresh") is True and recovered_preview.get("row_count") == 3,
        "full pipeline did not recover after failed and scoped runs", {"job": recovery, "preview": recovered_preview},
    )
    record(receipt, "failed run marks output stale and a subsequent full run recovers current output", {
        "failed_job": failed["id"], "failed_exit": failed["exit_code"],
        "scoped_job": scoped["id"], "scoped_status": scoped["status"], "scoped_succeeded": scoped_succeeded,
        "recovery_job": recovery["id"], "recovered_rows": recovered_preview["row_count"],
        "recovered_values_sha256": hashlib.sha256(json.dumps(recovered_values, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    })


def verify_trust_question(receipt: dict[str, Any], project: Path) -> None:
    shown = wait_for(
        lambda: browser_eval(
            "({open: document.querySelector('#trust-dialog').open, path: document.querySelector('#trust-path').textContent,"
            " disabled: document.querySelector('#trust-yes').disabled, focus: document.activeElement.id,"
            " nodes: window.studio.snapshot().nodes})"
        ),
        lambda value: value and value["open"], timeout=60, label="trust question",
    )
    assert_that(shown["path"] == str(project.resolve()) and shown["nodes"] == 0, "wrong trust question", shown)
    assert_that(shown["focus"] == "trust-other", "trusting is the default answer", shown)
    browser(["press", "Escape"])
    browser(["press", "Escape"])
    assert_that(browser_eval("document.querySelector('#trust-dialog').open"), "Escape closed the trust question")
    assert_that(api("/api/state")[1]["trusted"] is False, "trusted without an answer")
    wait_for(lambda: browser_eval("document.querySelector('#trust-yes').disabled"), lambda value: value is False,
             timeout=10, label="trust button")
    # A click meant for a window in front of Studio must not land on the button.
    away = browser_eval(
        "new Promise(done => { const button = document.querySelector('#trust-yes'); document.hasFocus = () => false;"
        " window.dispatchEvent(new Event('blur')); setTimeout(() => { const behind = button.disabled; delete document.hasFocus;"
        " window.dispatchEvent(new Event('focus')); done([behind, button.disabled]); }, 1500); })"
    )
    assert_that(away == [True, True], "the trust button works behind another window", away)
    wait_for(lambda: browser_eval("document.querySelector('#trust-yes').disabled"), lambda value: value is False,
             timeout=10, label="trust button after coming back")
    browser(["click", "#trust-yes"])
    wait_for(lambda: api("/api/state")[1], lambda value: value["trusted"] is True, timeout=30, label="saved answer")
    record(receipt, "the project is used only after the trust question is answered", shown)


def wait_repl(query_id: str, timeout: float = 120) -> dict[str, Any]:
    return wait_api(
        f"/api/repl/query?id={quote(query_id)}", lambda value: value.get("status") in TERMINAL,
        timeout, f"REPL query {query_id}",
    )


def start_repl_query(sql: str) -> str:
    status, payload = api("/api/repl/query", {"sql": sql})
    assert_that(status == 202 and isinstance(payload.get("query_id"), str), "REPL rejected query", payload)
    return payload["query_id"]


def verify_repl(receipt: dict[str, Any]) -> None:
    status, started = api("/api/repl/start", {})
    assert_that(status == 202, "REPL start rejected", started)
    ready = wait_api("/api/repl/status", lambda value: value.get("ready") is True, 120, "project-bound REPL")
    success = wait_repl(start_repl_query("SELECT COUNT(*) AS n FROM customer_ltv"))
    failure = wait_repl(start_repl_query("SELECT definitely_missing FROM customer_ltv"))
    assert_that(success.get("status") == "succeeded", "REPL success path failed", success)
    assert_that(failure.get("status") == "failed", "REPL failure was not visible", failure)
    long_id = start_repl_query("SELECT sum(i) FROM range(1000000000000) AS values(i)")
    wait_api(f"/api/repl/query?id={quote(long_id)}", lambda value: value.get("status") == "running", 15, "cancellable REPL query")
    cancel_status, _ = api(f"/api/repl/query/{quote(long_id)}/cancel", {})
    assert_that(cancel_status == 200, "REPL cancellation rejected")
    cancelled = wait_repl(long_id, 30)
    recovered = wait_repl(start_repl_query("SELECT 1 AS recovered"))
    assert_that(cancelled.get("status") == "cancelled" and recovered.get("status") == "succeeded", "REPL did not recover after cancellation", {"cancelled": cancelled, "recovered": recovered})
    record(receipt, "project-bound REPL covers success, failure, cancellation, and recovery", {
        "project_path": ready.get("project_path"), "success_rows": success.get("rows"),
        "failure": failure.get("error"), "cancelled_query": long_id,
    })


def verify_native_completion(receipt: dict[str, Any]) -> None:
    source = (
        "new Promise((resolve,reject)=>{let n=0,t=setInterval(()=>{let s=window.studio?.snapshot();"
        "if(s?.nodes===6){clearInterval(t);resolve({nodes:s.nodes,edges:s.edges})}else if(n++>240){clearInterval(t);reject(Error('native readiness timeout'))}},100)})\n"
        "(async()=>{await studio.selectNode('transform.clean_orders');studio.setMainView('yaml');"
        "const e=document.querySelector('#code-editor'),needle='o.order_id',i=e.value.indexOf(needle);"
        "e.value=e.value.replace(needle,'o.am');e.dispatchEvent(new Event('input',{bubbles:true}));"
        "e.setSelectionRange(i+4,i+4);e.focus();e.dispatchEvent(new KeyboardEvent('keydown',{key:'i',ctrlKey:true,bubbles:true}));"
        "return new Promise((resolve,reject)=>{let n=0,t=setInterval(()=>{let p=document.querySelector('#completion-popup');"
        "if(p&&!p.hidden){clearInterval(t);const before=e.value,labels=[...p.querySelectorAll('.completion-option')].map(x=>x.dataset.label||x.textContent.trim());"
        "const option=[...p.querySelectorAll('.completion-option')].find(x=>(x.dataset.label||x.textContent).trim().startsWith('amount'));"
        "if(!option){reject(Error('native amount option missing'));return}option.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,button:0}));"
        "const accepted=e.value,undo=document.execCommand('undo'),undone=e.value;resolve({labels,active:e.getAttribute('aria-activedescendant'),"
        "controls:e.getAttribute('aria-controls'),focused:document.activeElement===e,before,accepted,undo,undone})}"
        "else if(n++>240){clearInterval(t);reject(Error('native completion timeout'))}},10)})})()\n"
    )
    native_environment = os.environ.copy()
    native_environment[WINDOW_ENV] = ACCESS[TOKEN_HEADER]
    process = subprocess.Popen(
        [str(WEBFRAME), "-e", "-c", "-w", "1280x800", BASE], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=native_environment,
    )
    assert process.stdin is not None and process.stdout is not None
    output = ""
    deadline = time.monotonic() + 15
    native_ready = False
    while not native_ready and time.monotonic() < deadline:
        process.stdin.write("typeof window.studio\n")
        process.stdin.flush()
        ready, _, _ = select.select([process.stdout], [], [], min(1, max(0, deadline - time.monotonic())))
        if not ready:
            continue
        line = process.stdout.readline()
        output += line
        native_ready = "object" in line
    assert_that(native_ready, "native Webframe did not become ready after private bootstrap", output[-2000:])
    process.stdin.write(source)
    process.stdin.close()
    try:
        returncode = process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        returncode = process.wait(timeout=10)
    output += process.stdout.read()
    lines = [line for line in output.splitlines() if line.strip().startswith("{")]
    assert_that(returncode == 0 and len(lines) >= 2, "native Webframe acceptance failed", {
        "returncode": returncode, "output": output[-4000:],
    })
    ready, completion = json.loads(lines[-2]), json.loads(lines[-1])
    assert_that(ready == {"nodes": 6, "edges": 5}, "native Webframe loaded wrong project", ready)
    assert_that(any(label.startswith("amount") for label in completion["labels"]), "native completion omitted amount", completion)
    assert_that(completion["controls"] == "completion-popup" and completion["focused"], "native completion accessibility/focus failed", completion)
    assert_that("o.amount" in completion["accepted"] and completion["undo"] is True and completion["undone"] == completion["before"], "native edit engine did not undo completion once", completion)
    record(receipt, "native Webframe loads the project and its edit engine accepts then undoes completion once", {
        "binary": str(WEBFRAME), "labels": completion["labels"][:20], "focused": completion["focused"],
        "undo": completion["undo"], "restored_exactly": completion["undone"] == completion["before"],
    })


def main() -> None:
    global BASE
    assert_that(RUNTIME_PYTHON.is_file(), "managed runtime is missing", RUNTIME_PYTHON)
    assert_that(WEBFRAME.is_file(), "native Webframe is missing", WEBFRAME)
    assert_that(shutil.which("agent-browser"), "agent-browser is missing")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "result": "running", "candidate": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "fixture": "source-only disposable copy of demo with synthetic CSV inputs and no inherited target", "provider_requests": 0,
        "source_hashes": {
            name: sha256(ROOT / name)
            for name in (
                "app.js", "engine_bridge.py", "index.html", "server.py", "studio_lint.py",
                "styles.css", "tests/studio_v1_e2e.py",
            )
        },
        "checks": [], "blockers": [],
    }
    launcher: subprocess.Popen[str] | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="seeknal-studio-v1-") as temporary:
            scratch = Path(temporary)
            project = scratch / "project"
            shutil.copytree(
                ROOT / "demo", project,
                ignore=shutil.ignore_patterns(".omc", "logs", "target", "__pycache__", ".seeknal"),
            )
            assert_that(not (project / "target").exists(), "source-only fixture inherited generated target output")
            python_file = project / "seeknal" / "scratch_check.py"
            registry = scratch / "projects.json"
            log_path = scratch / "launcher.log"
            port = free_port()
            BASE = f"http://127.0.0.1:{port}"
            environment = {
                key: value for key, value in os.environ.items()
                if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__", "ATLAS_API_URL", "ATLAS_PORTAL_URL"}
            }
            environment.update({
                "BROWSER": "/usr/bin/true", "PYTHONUNBUFFERED": "1",
                "SEEKNAL_STUDIO_AGENT_MODE": "external", "SEEKNAL_STUDIO_PROJECTS_FILE": str(registry),
            })
            with log_path.open("w") as log:
                launcher = subprocess.Popen(
                    [sys.executable, str(ROOT / "launch.py"), "--browser", "--project", str(project), "--port", str(port)],
                    cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
                    text=True, start_new_session=True,
                )
            link = wait_for(
                lambda: read_access_link(log_path.read_text(errors="replace")), bool,
                timeout=120, label="private launcher link",
            )
            ACCESS[TOKEN_HEADER] = link_secret(link)
            state = wait_api(
                "/api/state", lambda value: Path(value.get("project_path", "")).resolve() == project.resolve(),
                60, "disposable project",
            )
            assert_that(state.get("seeknal_version") == "2.14.0", "wrong runtime", state)
            browser(["set", "viewport", "1584", "992"])
            browser(["open", link])
            verify_trust_question(receipt, project)
            wait_for(
                lambda: browser_eval("window.studio?.snapshot()"),
                lambda value: value and value.get("nodes") == 6,
                timeout=60, label="Studio browser",
            )
            original = verify_completion_ui(receipt)
            verify_diagnostics_and_definition(receipt, original)
            python_file.write_text(
                "from pathlib import Path\n\n"
                "Path('python-executed.marker').write_text('project code executed')\n\n"
                "def syntax_only_probe():\n"
                "    return 1\n"
            )
            verify_python_editor(receipt, python_file)
            verify_draft_apply_and_run(receipt)
            verify_repl(receipt)
            verify_native_completion(receipt)
            if receipt["blockers"]:
                raise AssertionError(
                    "release blockers: " + "; ".join(item["name"] for item in receipt["blockers"])
                )
            receipt.update({
                "result": "passed", "project_source": "demo copy", "seeknal_version": state["seeknal_version"],
                "project_tree_after_sha256": hashlib.sha256("\n".join(
                    f"{path.relative_to(project)}:{sha256(path)}" for path in sorted(project.rglob("*")) if path.is_file()
                ).encode()).hexdigest(),
            })
    except Exception as error:
        receipt.update({"result": "failed", "failure": f"{type(error).__name__}: {error}"})
        raise
    finally:
        try:
            browser(["close"], timeout=10)
        except (AssertionError, json.JSONDecodeError, OSError, subprocess.SubprocessError):
            pass
        if launcher is not None and launcher.poll() is None:
            os.killpg(launcher.pid, signal.SIGTERM)
            try:
                launcher.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(launcher.pid, signal.SIGKILL)
                launcher.wait(timeout=10)
        RECEIPT.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
