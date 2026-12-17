"""A lost SSH connection in a real browser and with the real app window.

Run by hand, like studio_v1_e2e.py. A small `ssh` on PATH plays the remote host
with a folder on this computer, so no other machine is used.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import studio_v1_e2e as studio
from trusted_server import trust_beforehand

ROOT = Path(__file__).resolve().parents[1]
FAKE_SSH = f"""#!{sys.executable}
import json, os, signal, socket, subprocess, sys, threading
home = os.environ["FAKE_REMOTE_HOME"]
if os.path.exists(os.path.join(home, "unreachable")):
    sys.exit("ssh: connect to host devbox: simulated failure")
os.environ["HOME"] = home
for name in [name for name in os.environ if name.startswith("SEEKNAL_")]:
    del os.environ[name]
with open(os.path.join(home, "pids"), "a") as pids:
    pids.write(f"{{os.getpid()}}\\n")
if "-L" in sys.argv:
    path, _, port = sys.argv[sys.argv.index("-L") + 1].partition(":127.0.0.1:")
    server = socket.socket(socket.AF_UNIX)
    server.bind(path); server.listen()
    def copy(source, target):
        try:
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    while True:
        client = server.accept()[0]
        upstream = socket.create_connection(("127.0.0.1", int(port)))
        for pair in ((client, upstream), (upstream, client)):
            threading.Thread(target=copy, args=pair, daemon=True).start()
command = sys.argv[-1]
if "ensure-runtime" in command:
    print(json.dumps({{"python": {str(studio.RUNTIME_PYTHON)!r}, "seeknal_version": "x"}}))
    sys.exit(0)
# The command only hears that the connection is gone because its input ends.
child = subprocess.Popen(["/bin/sh", "-c", command], cwd=home, stdin=subprocess.PIPE)
def forward():
    while data := os.read(0, 65536):
        child.stdin.write(data); child.stdin.flush()
    child.stdin.close()
threading.Thread(target=forward, daemon=True).start()
sys.exit(child.wait())
"""
PAGE = (
    "({banner: document.querySelector('#connection').hidden ? '' : document.querySelector('#connection-text').textContent,"
    " action: document.querySelector('#connection-action').hidden ? '' : document.querySelector('#connection-action').textContent,"
    " code: document.querySelector('#code-editor').value, sql: document.querySelector('#repl-editor').value,"
    " dirty: studio.snapshot().dirty, mark: window.sameVisit === true, name: document.querySelector('#project-name').textContent,"
    " repl: document.querySelector('#repl-status')?.textContent, status: document.querySelector('#status-message').textContent})"
)


def page(label: str, accept, timeout: float = 120) -> dict:
    return studio.wait_for(lambda: studio.browser_eval(PAGE), lambda value: value and accept(value), timeout=timeout, label=label)


def lose_connection(remote_home: Path) -> None:
    pids = remote_home / "pids"
    for pid in pids.read_text().split():
        try:
            os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
    pids.write_text("")


def scenario(scratch: Path, window: bool, shots: list[str], *, trusted: bool = True) -> None:
    remote_home, home, binaries = scratch / "remote", scratch / "home", scratch / "bin"
    for folder in (remote_home, home, binaries):
        folder.mkdir()
    (binaries / "ssh").write_text(FAKE_SSH)
    (binaries / "ssh").chmod(0o755)
    remote, local = remote_home / "shop", scratch / "local"
    for project in (remote, local):
        shutil.copytree(ROOT / "demo", project, ignore=shutil.ignore_patterns(".omc", "logs", "target", ".seeknal", "__pycache__"))
    (local / "seeknal_project.yml").write_text((local / "seeknal_project.yml").read_text().replace("name: ", "name: local_", 1))
    before = (local / studio.TRANSFORM).read_bytes()
    registry = trust_beforehand(scratch / "projects.json", local)
    port, log_path = studio.free_port(), scratch / "launcher.log"
    studio.BASE = f"http://127.0.0.1:{port}"
    environment = {
        "PATH": f"{binaries}:{os.environ['PATH']}", "HOME": str(home), "BROWSER": "/usr/bin/true", "PYTHONUNBUFFERED": "1",
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "FAKE_REMOTE_HOME": str(remote_home),
        "SEEKNAL_STUDIO_AGENT_MODE": "external", "SEEKNAL_STUDIO_PROJECTS_FILE": registry, "SEEKNAL_WEBFRAME": str(studio.WEBFRAME),
    }
    launcher = None
    try:
        with log_path.open("w") as log:
            launcher = subprocess.Popen(
                [sys.executable, str(ROOT / "launch.py"), *([] if window else ["--browser"]), "--project", str(local), "--port", str(port)],
                cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, text=True, start_new_session=True,
            )
        link = studio.wait_for(lambda: studio.read_access_link(log_path.read_text(errors="replace")), bool, timeout=120, label="link")
        studio.ACCESS.clear()
        studio.ACCESS[studio.TOKEN_HEADER] = studio.link_secret(link)
        saved = studio.api("/api/workspaces", {"name": "Shop", "host": "devbox", "path": str(remote)}, timeout=120)[1]
        studio.api("/api/workspaces/open", {"id": saved["workspace"]["id"]}, timeout=120)

        def state() -> dict:
            return studio.api("/api/state", timeout=10)[1]

        studio.wait_for(state, lambda value: value.get("remote"), timeout=180, label="remote project")
        if not trusted:
            # The connection is lost while Studio asks whether the project is trusted.
            studio.browser(["open", link])
            asks = "document.querySelector('#trust-dialog').open"
            studio.wait_for(lambda: studio.browser_eval(asks), bool, timeout=60, label="trust question")
            (remote_home / "unreachable").touch()
            lose_connection(remote_home)
            page("way out of the trust question", lambda value: value["action"].startswith("Open "), 240)
            studio.assert_that(studio.browser_eval(asks) is False, "the trust question covers the way on")
            studio.browser(["click", "#connection-action"])
            page("local project", lambda value: value["name"] == "local" and value["status"] == "Seeknal Studio ready" and not value["banner"])
            print("lost connection, trust question: passed")
            return
        studio.api("/api/trust", {"path": state()["project_path"], "trusted": True})

        def windows() -> list[str]:
            return subprocess.run(["pgrep", "-P", str(launcher.pid), "-f", "webframe"], capture_output=True, text=True).stdout.split()

        opened = windows()
        studio.assert_that(len(opened) == (1 if window else 0), "unexpected windows", opened)
        studio.browser(["set", "viewport", "1584", "992"])
        studio.browser(["open", link])
        page("remote page", lambda value: value["status"] == "Seeknal Studio ready")
        studio.browser_eval(f"(()=>{{window.sameVisit=true;document.querySelector('[data-path=\"{studio.TRANSFORM}\"]').click();return true}})()")
        page("opened file", lambda value: value["status"] == f"Opened {studio.TRANSFORM}" and "clean_orders" in value["code"])
        text = studio.browser_eval(
            "(()=>{const e=document.querySelector('#code-editor');e.value+='\\n# not saved\\n';e.dispatchEvent(new Event('input',{bubbles:true}));"
            "const s=document.querySelector('#repl-editor');s.value='SELECT 42 AS mine';s.dispatchEvent(new Event('input',{bubbles:true}));return e.value})()"
        )
        kept = lambda value: value["code"] == text and value["sql"] == "SELECT 42 AS mine" and value["dirty"] and value["mark"]
        studio.assert_that(kept(studio.browser_eval(PAGE)), "the text was not entered", studio.browser_eval(PAGE))

        runtime = state()["runtime_id"]
        lose_connection(remote_home)
        back = page("reconnected page", lambda value: value["banner"].startswith("Connected to devbox again"), 240)
        studio.assert_that(kept(back) and back["action"] == "OK", "text was lost when Studio reconnected", back)
        studio.assert_that(state()["runtime_id"] != runtime and windows() == opened, "the window was opened again", windows())
        if shots:
            studio.browser(["screenshot", shots[0]])
        studio.browser(["click", "#connection-action"])
        # The page works again without a reload.
        press_save = "(()=>{document.dispatchEvent(new KeyboardEvent('keydown',{key:'s',metaKey:true,bubbles:true}));return true})()"
        studio.browser_eval(press_save)  # A dry run first, then the save.
        studio.wait_for(lambda: studio.browser_eval("document.querySelector('#editor-flow').dataset.phase"),
                        lambda value: value == "passed", timeout=120, label="dry run after reconnecting")
        studio.browser_eval(press_save)
        studio.wait_for(lambda: (remote / studio.TRANSFORM).read_text(), lambda value: value.endswith("# not saved\n"), timeout=30, label="saved file")

        studio.browser_eval(
            "(()=>{const e=document.querySelector('#code-editor');e.value+='# second\\n';e.dispatchEvent(new Event('input',{bubbles:true}))})()")
        (remote_home / "unreachable").touch()
        studio.browser_eval(press_save)
        studio.wait_for(lambda: studio.browser_eval("state.activeJob?.status"), bool, timeout=30, label="running dry run")
        lose_connection(remote_home)
        other = page("page of another project", lambda value: "cannot save or run" in value["banner"] and value["action"].startswith("Open "), 240)
        studio.assert_that(other["code"].endswith("# second\n") and other["dirty"] and other["mark"] and windows() == opened, "text was lost", other)
        if len(shots) > 1:
            studio.browser(["screenshot", shots[1]])
        studio.browser_eval("(async()=>{await loadWorkspaces();return true})()")  # As the workspace menu does.
        time.sleep(4)
        quiet = studio.browser_eval("({timer:document.querySelectorAll('.fatal-banner').length,job:state.activeJob})")
        studio.assert_that(studio.browser_eval(PAGE)["action"].startswith("Open ") and quiet == {"timer": quiet["timer"], "job": None}, "the way on is gone", quiet)
        # The page does not become a page of the other project either.
        stale = studio.browser_eval("(async()=>{try{await refreshWorkspaceState();return 'taken over'}catch(error){return [error.message,!!state.project.remote]}})()")
        studio.assert_that("another project" in stale[0] and stale[1] is True, "the page took over another project", stale)
        refused = studio.browser_eval(
            "(async()=>{const hash='0'.repeat(64);try{await api('/api/file',{method:'POST',body:{path:'" + studio.TRANSFORM + "',content:'x',base_hash:hash}});return 'saved'}"
            "catch(error){return [error.status,error.payload.error_code]}})()")
        studio.assert_that(refused == [409, "other_project"], "a page wrote to another project", refused)
        studio.assert_that((local / studio.TRANSFORM).read_bytes() == before, "the local project changed")
        studio.browser(["click", "#connection-action"])
        page("local project", lambda value: not value["mark"] and value["name"] == "local" and value["status"] == "Seeknal Studio ready" and not value["banner"])
    finally:
        subprocess.run(["agent-browser", "--session", studio.SESSION, "close"], capture_output=True, timeout=30, check=False)
        if launcher is not None and launcher.poll() is None:
            os.killpg(launcher.pid, signal.SIGTERM)
            launcher.wait(timeout=30)
        if (remote_home / "pids").exists():
            lose_connection(remote_home)
        # Nothing may go on running on the host after the connection is gone.
        studio.wait_for(lambda: subprocess.run(["pgrep", "-f", str(remote_home)], capture_output=True, text=True).stdout,
                        lambda value: not value, timeout=60, label="end of the remote processes")
    print(f"lost connection, {'app window' if window else 'browser'}: passed")


def main() -> None:
    shots = [item for item in sys.argv[1:] if item != "--no-window"]
    for window, trusted in ((False, True), (False, False), (True, True)):
        if window and "--no-window" in sys.argv:
            continue
        with tempfile.TemporaryDirectory(prefix="seeknal-studio-reconnect-") as temporary:
            scenario(Path(temporary).resolve(), window, [] if window or not trusted else shots, trusted=trusted)


if __name__ == "__main__":
    main()
