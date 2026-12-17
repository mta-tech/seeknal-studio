"""Nothing in a project is used until the user says that they trust it."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from local_access import SECRET_ENV, TOKEN_HEADER  # noqa: E402
from project_service import ProjectNotTrustedError, ProjectService  # noqa: E402

SECRET = "test-ui-secret-0123456789abcdefghijklmnopqrstuv"
NOT_TRUSTED = "project_not_trusted"


def make_project(folder: Path) -> Path:
    shutil.copytree(ROOT / "demo", folder, ignore=shutil.ignore_patterns("target", ".seeknal", "logs", "__pycache__"))
    return folder.resolve()


def contents(folder: Path) -> dict[str, tuple[int, int]]:
    return {str(path.relative_to(folder)): (path.lstat().st_size, path.lstat().st_mtime_ns)
            for path in sorted(folder.rglob("*"))}


def routes(method: str) -> set[str]:
    """Every API route that server.py answers, read from its code."""
    source = (ROOT / "server.py").read_text()
    body = source.split(f"    def do_{method}(self)", 1)[1].split("\n    def ", 1)[0]
    found = set(re.findall(r'(?:==|startswith\() ?"(/api/[^"]*)"', body))
    return {route + "x" if route.endswith("/") else route for route in found}


class StoredAnswerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = self.root / "studio" / "projects.json"
        self.project = make_project(self.root / "project")

    def open(self, project: Path | None = None, **options) -> ProjectService:
        return ProjectService(project or self.project, busy=list, config_path=self.config, **options)

    def trust(self) -> ProjectService:
        service = self.open()
        service.answer_trust(str(self.project), True)
        return service

    def test_the_answer_is_no_until_given_and_is_then_remembered(self):
        before = contents(self.project)
        service = self.open()
        self.assertFalse(service.trusted)
        with self.assertRaisesRegex(ProjectNotTrustedError, "until you say that you trust it"):
            service.require_trust()
        service.answer_trust(str(self.project), True)
        self.assertTrue(service.trusted)
        self.assertTrue(self.open().trusted)
        self.assertEqual(0o600, self.config.stat().st_mode & 0o777)
        self.assertEqual(before, contents(self.project))

    def test_only_an_answer_for_the_open_project_counts(self):
        service = self.open()
        for path, trusted in ((str(self.root), True), (None, True), (str(self.project) + "/", True),
                              (str(self.project), "yes"), (str(self.project), 1), (str(self.project), None)):
            with self.subTest(path=path, trusted=trusted), self.assertRaises(ValueError):
                service.answer_trust(path, trusted)
        self.assertFalse(service.trusted)
        self.assertFalse(self.config.exists())

    def test_it_asks_again_for_a_moved_copied_or_replaced_folder(self):
        self.trust()
        copy = self.root / "copy"
        shutil.copytree(self.project, copy)
        self.assertFalse(self.open(copy).trusted)
        moved = self.root / "moved"
        self.project.rename(moved)
        self.assertFalse(self.open(moved).trusted)
        # ``moved`` still exists, so the new folder cannot get its number.
        copy.rename(self.project)
        self.assertFalse(self.open().trusted)

    def test_a_folder_replaced_while_open_is_refused_at_once(self):
        service = self.trust()
        self.project.rename(self.root / "old")
        self.assertFalse(service.trusted)
        make_project(self.project)
        self.assertFalse(service.trusted)
        with self.assertRaisesRegex(ProjectNotTrustedError, "moved or replaced while it was open"):
            service.require_trust()
        with self.assertRaisesRegex(ProjectNotTrustedError, "moved or replaced while it was open"):
            service.answer_trust(str(self.project), True)

    @unittest.skipUnless(sys.platform == "darwin", "Python shows no creation time on Linux")
    def test_the_creation_time_tells_a_reused_folder_number_apart(self):
        self.trust()
        settings = json.loads(self.config.read_text())
        settings["trusted"][0]["created"] -= 1
        self.config.write_text(json.dumps(settings))
        self.assertFalse(self.open().trusted)

    def test_taking_trust_back_also_counts_for_the_folders_earlier_names(self):
        self.trust()
        other = make_project(self.root / "other")
        self.open(other).answer_trust(str(other), True)
        moved = self.root / "moved"
        self.project.rename(moved)
        service = self.open(moved)
        service.answer_trust(str(moved), True)
        service.answer_trust(str(moved), False)
        self.assertFalse(self.open(moved).trusted)
        moved.rename(self.project)
        self.assertFalse(self.open().trusted)
        self.assertTrue(self.open(other).trusted)

    def test_a_settings_folder_that_cannot_be_written_gives_a_clear_error(self):
        service = self.trust()
        self.config.unlink()
        self.config.parent.chmod(0o500)
        self.addCleanup(self.config.parent.chmod, 0o700)
        service = self.open()
        with self.assertRaisesRegex(RuntimeError, "cannot write Studio's settings|unsafe"):
            service.answer_trust(str(self.project), True)
        self.assertFalse(service.trusted)

    def test_changed_files_do_not_bring_the_question_back(self):
        self.trust()
        (self.project / "seeknal_project.yml").write_text("name: changed\n")
        (self.project / "new.txt").write_text("new\n")
        self.assertTrue(self.open().trusted)

    def test_taking_trust_back_applies_the_next_time(self):
        service = self.trust()
        service.answer_trust(str(self.project), False)
        self.assertTrue(service.trusted)
        self.assertFalse(self.open().trusted)

    def test_an_unsafe_or_damaged_file_is_no_answer(self):
        self.trust()
        good = self.config.read_text()
        for name, change in {
            "readable by others": lambda: self.config.chmod(0o644),
            "damaged": lambda: self.config.write_text(good[:-3]),
            "not a list": lambda: self.config.write_text(json.dumps({"trusted": {str(self.project): True}})),
            "only a path": lambda: self.config.write_text(json.dumps({"trusted": [str(self.project)]})),
            "no folder number": lambda: self.config.write_text(json.dumps({"trusted": [{"path": str(self.project)}]})),
        }.items():
            with self.subTest(name):
                self.config.write_text(good)
                self.config.chmod(0o600)
                self.assertTrue(self.open().trusted)
                change()
                self.assertFalse(self.open().trusted)
        elsewhere = self.root / "elsewhere.json"
        elsewhere.write_text(good)
        elsewhere.chmod(0o600)
        self.config.unlink()
        self.config.symlink_to(elsewhere)
        service = self.open()
        self.assertFalse(service.trusted)
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            service.answer_trust(str(self.project), True)
        self.assertFalse(service.trusted)

    def test_the_answer_keeps_the_other_settings_and_they_keep_the_answer(self):
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({"last": "/x", "recent": ["/x"], "workspaces": []}))
        self.config.chmod(0o600)
        service = self.trust()
        saved = json.loads(self.config.read_text())
        self.assertEqual(("/x", ["/x"], []), (saved["last"], saved["recent"], saved["workspaces"]))
        service.save_workspace("Name", str(self.project), None)
        service._persist(self.project)
        self.assertTrue(self.open().trusted)


class OwnDemoTests(unittest.TestCase):
    def trusted(self, project: Path, home: Path) -> bool:
        code = "import json, server; print(json.dumps(server.PROJECTS.trusted))"
        environment = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                       "SEEKNAL_STUDIO_PROJECT": str(project), "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=environment,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_only_the_demo_where_studio_put_it_is_not_asked_about(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            self.assertTrue(self.trusted(ROOT / "demo", home))
            self.assertFalse(self.trusted(make_project(home / "demo"), home))
            self.assertFalse(self.trusted(make_project(home / "Demo copy" / "demo"), home))


class UntrustedProjectTests(unittest.TestCase):
    """A real service, with an AI provider set up, on a project nobody trusts yet."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        support = self.home / "Library" / "Application Support" / "Seeknal Studio"
        support.mkdir(parents=True)
        self.contacted: list[bytes] = []
        provider = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(provider.close)
        threading.Thread(target=self.answer_provider, args=(provider,), daemon=True).start()
        agent = support / "agent.json"
        agent.write_text(json.dumps({"provider": "ollama", "model": "synthetic", "api_key_file": "",
                                     "base_url": f"http://127.0.0.1:{provider.getsockname()[1]}"}))
        agent.chmod(0o600)
        self.project = make_project(self.root / "project")
        (self.project / ".env").write_text("SYNTHETIC=1\n")
        (self.project / "target").mkdir()
        for name in ("studio_state.json", "studio_materialization.json"):
            (self.project / "target" / name).write_text("{}")
        self.used = self.root / "used"
        self.process = None
        self.start()

    def answer_provider(self, provider: socket.socket) -> None:
        while True:
            try:
                client, _address = provider.accept()
            except OSError:
                return
            with client:
                self.contacted.append(client.recv(200))

    def start(self) -> None:
        self.stop()
        port_file = self.root / "port"
        port_file.unlink(missing_ok=True)
        environment = {
            "HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1",
            "SEEKNAL_STUDIO_PROJECT": str(self.project), "SEEKNAL_STUDIO_PORT": "0",
            "SEEKNAL_STUDIO_PORT_FILE": str(port_file), SECRET_ENV: SECRET,
        }
        # The service as it is, plus a record of every file and folder of the project that it opens.
        code = f"""
import os, runpy, sys
record = os.open({str(self.used)!r}, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
def watch(event, arguments):
    if event.split(".")[0] in {{"open", "os", "shutil"}} and {str(self.project)!r} in repr(arguments):
        os.write(record, (event + " " + repr(arguments)[:300] + chr(10)).encode())
sys.addaudithook(watch)
sys.argv = [{str(ROOT / "server.py")!r}]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        self.process = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=environment,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 60
        while not (port_file.is_file() and port_file.read_text().endswith("\n")):
            self.assertIsNone(self.process.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.port = int(port_file.read_text())

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            self.process.wait(timeout=30)
            self.process = None

    def request(self, path: str, payload: dict | None = None, *, secret: str | None = SECRET,
                origin: str | None = "own", headers: dict | None = None) -> tuple[int, dict]:
        sent = {"Content-Type": "application/json", **(headers or {})}
        if secret:
            sent[TOKEN_HEADER] = secret
        if origin:
            sent["Origin"] = f"http://127.0.0.1:{self.port}" if origin == "own" else origin
        data = json.dumps(payload).encode() if payload is not None else None
        try:
            with urlopen(Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=sent), timeout=60) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            body = error.read()
            try:
                return error.code, json.loads(body)
            except ValueError:
                return error.code, {"error": body.decode()}

    def trust(self, **options) -> tuple[int, dict]:
        return self.request("/api/trust", {"path": str(self.project), "trusted": True}, **options)

    def children(self) -> list[str]:
        return subprocess.run(["pgrep", "-P", str(self.process.pid)], capture_output=True, text=True).stdout.split()

    def test_before_the_answer_every_route_is_refused_and_nothing_happens(self):
        before = contents(self.project)
        allowed = {"GET": {"/api/instance", "/api/state", "/api/activity", "/api/projects", "/api/workspaces"},
                   "POST": {"/api/trust", "/api/projects/browse", "/api/projects/open", "/api/workspaces",
                            "/api/workspaces/remove", "/api/workspaces/open"}}
        for method in ("GET", "POST"):
            found = routes(method)
            self.assertGreater(len(found), 15)
            self.assertLessEqual(allowed[method], found)
            for route in sorted(found - allowed[method]) + ["/api/not-written-yet"]:
                with self.subTest(method=method, route=route):
                    status, body = self.request(route, {} if method == "POST" else None)
                    self.assertEqual((403, NOT_TRUSTED), (status, body.get("error_code")))
        status, state = self.request("/api/state")
        self.assertEqual((200, False, str(self.project)), (status, state["trusted"], state["project_path"]))
        self.assertNotIn("files", state)
        for route in ("/api/instance", "/api/activity", "/api/projects", "/api/workspaces"):
            self.assertEqual(200, self.request(route)[0])
        time.sleep(2)
        self.assertEqual([], self.children())
        self.assertEqual([], self.contacted)
        self.assertEqual(before, contents(self.project))
        self.assertEqual("", self.used.read_text())
        # The control: the record does show files once the project is trusted.
        self.trust()
        self.assertTrue(self.request("/api/state")[1]["trusted"])
        self.assertIn("seeknal_project.yml", self.used.read_text())

    def test_damaged_results_of_earlier_runs_do_not_stop_studio(self):
        target = self.project / "target"
        for name, content in {"not text": b"\xff\xfe\x00", "too deep": b"[" * 200_000}.items():
            with self.subTest(name):
                for file in ("studio_state.json", "studio_materialization.json"):
                    (target / file).write_bytes(content)
                self.assertEqual((200, {"trusted": True}), self.trust())
                self.start()
                self.assertTrue(self.request("/api/state")[1]["trusted"])
                self.request("/api/trust", {"path": str(self.project), "trusted": False})
                self.start()
        self.addCleanup(target.chmod, 0o700)
        target.chmod(0)
        self.assertEqual((200, {"trusted": True}), self.trust())
        self.start()
        self.assertTrue(self.request("/api/state")[1]["trusted"])
        status, job = self.request("/api/jobs", {"action": "run"})
        self.assertEqual(202, status, job)
        job = job.get("job", job)
        deadline = time.monotonic() + 30
        while (seen := self.request(f"/api/jobs/{job['id']}")[1]).get("job", seen)["status"] in {"queued", "running"}:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        self.assertIn("cannot write to the project's target folder", seen.get("job", seen)["logs"])

    def test_only_the_studio_page_can_answer(self):
        for name, options in {
            "no session": {"secret": None},
            "wrong session": {"secret": "x" * 47},
            "no origin": {"origin": None},
            "another website": {"origin": "https://example.test"},
            "another local page": {"origin": f"http://127.0.0.1:{self.port + 1}"},
            "a frame without an origin": {"origin": "null"},
            "another host name": {"headers": {"Host": "example.test"}},
        }.items():
            with self.subTest(name):
                self.assertEqual(403, self.trust(**options)[0])
        self.assertEqual(400, self.request("/api/trust", {"path": "/another", "trusted": True})[0])
        # A link or an image can only send a GET.
        self.assertEqual(403, self.request(f"/api/trust?path={self.project}&trusted=true")[0])
        self.assertFalse(self.request("/api/state")[1]["trusted"])
        request = Request(f"http://127.0.0.1:{self.port}/", headers={TOKEN_HEADER: SECRET})
        with urlopen(request, timeout=10) as response:
            self.assertEqual("DENY", response.headers["X-Frame-Options"])
            self.assertEqual("frame-ancestors 'none'", response.headers["Content-Security-Policy"])

    def test_after_the_answer_the_project_opens_and_the_answer_is_kept(self):
        self.assertEqual((200, {"trusted": True}), self.trust())
        self.assertTrue(self.request("/api/state")[1]["trusted"])
        status, graph = self.request("/api/graph")
        self.assertEqual((200, 6), (status, len(graph["nodes"])))
        # The control for the test above: now the agent does start.
        deadline = time.monotonic() + 60
        while self.request("/api/agent/status")[1].get("state") == "not_started":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        self.start()
        self.assertTrue(self.request("/api/state")[1]["trusted"])
        self.assertEqual(200, self.request("/api/trust", {"path": str(self.project), "trusted": False})[0])
        self.assertEqual(200, self.request("/api/drafts")[0])
        self.start()
        self.assertFalse(self.request("/api/state")[1]["trusted"])

    def test_a_folder_replaced_while_open_is_refused(self):
        self.trust()
        self.assertEqual(200, self.request("/api/drafts")[0])
        self.project.rename(self.root / "old")
        make_project(self.project)
        for route, payload in (("/api/graph", None), ("/api/drafts", None), ("/api/jobs", {"action": "run"}),
                               ("/api/repl/start", {})):
            status, body = self.request(route, payload)
            self.assertEqual((403, NOT_TRUSTED), (status, body.get("error_code")), route)
        state = self.request("/api/state")[1]
        self.assertEqual((False, True), (state["trusted"], state["replaced"]))
        self.assertIn("moved or replaced", self.trust()[1]["error"])


class ProcessStartTests(unittest.TestCase):
    """The check also stands right before a process starts, after the route's own."""

    def test_every_process_in_the_backend_asks_for_the_trusted_environment(self):
        guarded = {"project_environment()", "self.environment()"}
        found = 0
        for node in ast.walk(ast.parse((ROOT / "server.py").read_text())):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"Popen", "run"} and ast.unparse(node.func.value) == "subprocess"):
                found += 1
                environment = next((ast.unparse(item.value) for item in node.keywords if item.arg == "env"), None)
                self.assertIn(environment, guarded, f"server.py line {node.lineno}")
        self.assertEqual(6, found)

    def test_no_process_starts_without_trust(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            project = make_project(home / "project")
            code = """
import subprocess, server
from project_service import ProjectNotTrustedError
def refuse(*arguments, **options):
    raise AssertionError("a process was started")
subprocess.run = refuse
subprocess.Popen.__init__ = refuse
agent = server.AGENT._create_runtime()
agent._config.update(provider="ollama", model="synthetic", base_url="http://127.0.0.1:9", api_key_file="")
for name, start in {
    "bridge": lambda: server.bridge("graph"),
    "editor": lambda: server.resolve_editor_details("a.yml", ""),
    "lint": lambda: server.LINT._fallback({}),
    "lint worker": lambda: server.LINT._start_worker(0),
    "repl": server.REPL._ensure_worker,
    "agent": lambda: agent._start_worker_serialized(5),
}.items():
    try:
        start()
    except ProjectNotTrustedError:
        print(name)
"""
            environment = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                           "SEEKNAL_STUDIO_PROJECT": str(project), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=environment,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(["bridge", "editor", "lint", "lint worker", "repl", "agent"],
                             result.stdout.splitlines(), result.stderr)

    def test_a_queued_job_does_not_start_after_the_folder_was_replaced(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            project = make_project(home / "project")
            code = """
import shutil, sys, time
from pathlib import Path
import server
server.PROJECTS.answered = True
server.JOBS.execution_lock.acquire()
job = server.JOBS.create("validate")
project = Path(server.PROJECT)
project.rename(project.with_name("old"))
shutil.copytree(project.with_name("old"), project)
server.JOBS.execution_lock.release()
while server.JOBS.get(job["id"])["status"] in {"queued", "running"}:
    time.sleep(0.05)
job = server.JOBS.get(job["id"])
print(job["status"], job["exit_code"], job["logs"])
"""
            environment = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                           "SEEKNAL_STUDIO_PROJECT": str(project), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=environment,
                                    capture_output=True, text=True, timeout=60)
            self.assertTrue(result.stdout.startswith("failed"), result.stdout + result.stderr)
            self.assertIn("moved or replaced while it was open", result.stdout)


    def test_a_job_leaves_a_folder_alone_that_took_the_projects_place(self):
        for moment in ("queued", "running", "closing"):
            with self.subTest(moment), tempfile.TemporaryDirectory() as temporary:
                home = Path(temporary).resolve()
                project = make_project(home / "project")
                outside = home / "outside"
                outside.mkdir()
                (outside / "studio_state.json").write_text("{}")
                code = f"""
import shutil, sys, time
from pathlib import Path
import server
server.PROJECTS.answered = True
project = Path(server.PROJECT)
def replace():
    project.rename(project.with_name("old"))
    shutil.copytree(project.with_name("old"), project, ignore=shutil.ignore_patterns("target"))
    (project / "target").symlink_to({str(outside)!r})
started = project.with_name("started")
real = server.subprocess.Popen
def stand_in(command, **options):
    return real([sys.executable, "-c", f"import time; open({{str(started)!r}}, 'w').close(); time.sleep(2)"], **options)
server.subprocess.Popen = stand_in
if {moment!r} == "queued":
    server.JOBS.execution_lock.acquire()
job = server.JOBS.create("run")
if {moment!r} == "queued":
    replace()
    server.JOBS.execution_lock.release()
else:
    while not started.exists():
        time.sleep(0.02)
    replace()
    if {moment!r} == "closing":
        server.JOBS.cancel_all()
while server.JOBS.get(job["id"])["status"] in {{"queued", "running"}} or server.JOBS.processes:
    time.sleep(0.05)
job = server.JOBS.get(job["id"])
print(job["status"], started.exists(), job["logs"])
"""
                environment = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                               "SEEKNAL_STUDIO_PROJECT": str(project), "PYTHONDONTWRITEBYTECODE": "1"}
                result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=environment,
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(0, result.returncode, result.stderr)
                if moment != "closing":
                    self.assertTrue(result.stdout.startswith(f"failed {moment == 'running'}"), result.stdout)
                    self.assertIn("moved or replaced while it was open", result.stdout)
                self.assertEqual({"studio_state.json": "{}"}, {file.name: file.read_text() for file in outside.iterdir()})


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (ROOT / "app.js").read_text()
        cls.html = (ROOT / "index.html").read_text()

    def test_the_page_asks_before_it_requests_anything_else(self):
        body = self.app.split("async function initialize() {", 1)[1].split("\nfunction ", 1)[0]
        asked = body.index("if (project.trusted !== true) { showTrustQuestion(project); return; }")
        self.assertEqual([], re.findall(r'\bapi\(', body[:asked]))
        self.assertEqual(1, body[:asked].count("await "))
        self.assertIn("await readProject();", body[:asked])
        read = self.app.split("async function readProject() {", 1)[1].split("\n}\n", 1)[0]
        self.assertEqual(["/api/state"], re.findall(r'\bapi\("([^"]+)"', read))
        self.assertEqual(1, read.count("await "))

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_button_works_only_after_a_second_in_front_of_the_user(self):
        function = "let trustButtonTimer;" + self.app.split("let trustButtonTimer;", 1)[1].split("\nasync function", 1)[0]
        script = """
let now = 0, timers = new Map(), next = 1, focused = true;
const setTimeout = (run, delay) => { timers.set(next, [now + delay, run]); return next++; };
const clearTimeout = (id) => timers.delete(id);
const pass = (time) => { now += time; for (const [id, [at, run]] of [...timers]) if (at <= now) { timers.delete(id); run(); } };
const document = { hasFocus: () => focused }, state = { project: {} };
const button = { disabled: false }, dialog = { open: true };
const $ = (name) => name === "#trust-yes" ? button : dialog;
""" + function + """
const seen = [];
const look = (name) => seen.push([name, button.disabled]);
armTrustButton(); look("shown"); pass(999); look("just before"); pass(1); look("after a second");
focused = false; armTrustButton(); look("left"); pass(60000); look("long in the background");
focused = true; armTrustButton(); look("back"); pass(1000); look("a second later");
state.project.replaced = true; armTrustButton(); pass(5000); look("replaced");
console.log(JSON.stringify(seen));
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual([["shown", True], ["just before", True], ["after a second", False], ["left", True],
                          ["long in the background", True], ["back", True], ["a second later", False],
                          ["replaced", True]], json.loads(result.stdout or "null"), result.stderr)
        self.assertIn('for (const name of ["focus", "blur"]) window.addEventListener(name, armTrustButton);', self.app)
        self.assertIn('$("#project-dialog").addEventListener("close", armTrustButton);', self.app)
        # Nothing else switches the button on.
        self.assertEqual(1, self.app.count('$("#trust-yes").disabled = false'))

    def test_trust_is_never_the_default_answer(self):
        button = re.search(r'<button id="trust-yes"[^>]*>', self.html).group()
        self.assertIn('type="button"', button)
        self.assertIn("disabled", button)
        self.assertRegex(self.html, r'<button id="trust-other"[^>]* autofocus>')
        dialog = self.html.split('<dialog id="trust-dialog"', 1)[1].split("</dialog>", 1)[0]
        self.assertNotIn("<form", dialog)


if __name__ == "__main__":
    unittest.main()
