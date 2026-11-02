from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runtime_resolver import resolve_runtime  # noqa: E402


RUNTIME = resolve_runtime()
PYTHON = RUNTIME.python
BRIDGE = ROOT / "engine_bridge.py"
CLEAN_ORDERS = "seeknal/transforms/clean_orders.yml"


def clean_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        environment.pop(name, None)
    environment["PYTHONUNBUFFERED"] = "1"
    return environment


def copy_demo(destination: Path) -> Path:
    project = destination / "demo"
    shutil.copytree(ROOT / "demo", project, ignore=shutil.ignore_patterns("logs", ".omc", "target"))
    (project / "target").mkdir()
    (project / "target" / "run_state.json").write_text("{}")
    return project


def wait_until(predicate, timeout: float = 5.0) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition was not met before timeout")


def process_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def queued(client, path: str, action: str | None = None) -> bool:
    with client._condition:
        return any(
            item["path"] == path and (action is None or item["action"] == action)
            for item in client._queue
        )


@unittest.skipUnless(PYTHON.is_file(), "Seeknal virtualenv is unavailable")
class LintWorkerProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project = copy_demo(Path(self.temporary.name))
        self.processes: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
        self.temporary.cleanup()

    def start_worker(self) -> subprocess.Popen:
        process = subprocess.Popen(
            [str(PYTHON), str(BRIDGE), "lint-worker", str(self.project)],
            cwd=self.project,
            env=clean_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            close_fds=True,
        )
        self.processes.append(process)
        self.assertEqual({"ready": True}, self.read_reply(process))
        return process

    def read_reply(self, process: subprocess.Popen) -> dict:
        assert process.stdout is not None
        descriptor = process.stdout.fileno()
        deadline = time.monotonic() + 5
        content_bytes = bytearray()
        os.set_blocking(descriptor, False)
        with selectors.DefaultSelector() as selector:
            selector.register(descriptor, selectors.EVENT_READ)
            while b"\n" not in content_bytes:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    process.kill()
                    process.wait(timeout=5)
                    self.fail("lint worker did not reply within 5 seconds")
                chunk = os.read(descriptor, 64 * 1024)
                if not chunk:
                    break
                content_bytes.extend(chunk)
        line = bytes(content_bytes).decode()
        if not line:
            detail = process.stderr.read() if process.stderr and process.poll() is not None else ""
            self.fail(detail or "worker closed stdout")
        return json.loads(line)

    def request(self, process: subprocess.Popen, request_id: str, path: str, content: str) -> dict:
        assert process.stdin is not None
        process.stdin.write(json.dumps({"id": request_id, "path": path, "content": content}) + "\n")
        process.stdin.flush()
        return self.read_reply(process)

    def test_start_and_reply_contract(self) -> None:
        process = self.start_worker()
        content = (self.project / CLEAN_ORDERS).read_text()
        reply = self.request(process, "first", CLEAN_ORDERS, content)
        self.assertEqual("first", reply["id"])
        self.assertEqual([], reply["diagnostics"])
        self.assertIsInstance(reply["rss_bytes"], int)
        self.assertGreater(reply["rss_bytes"], 0)

    def test_worker_exits_on_stdin_eof(self) -> None:
        process = self.start_worker()
        assert process.stdin is not None
        process.stdin.close()
        self.assertEqual(0, process.wait(timeout=5), process.stderr.read() if process.stderr else "")

    def test_worker_does_not_import_project_code(self) -> None:
        marker = Path(self.temporary.name) / "imported.marker"
        node = self.project / "seeknal" / "pipelines" / "evil.py"
        node.parent.mkdir(exist_ok=True)
        node.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('imported')\n")
        process = self.start_worker()
        reply = self.request(process, "evil", "seeknal/pipelines/evil.py", node.read_text())
        self.assertEqual([], reply["diagnostics"])
        self.assertFalse(marker.exists())

    def test_added_and_deleted_node_invalidate_cached_index(self) -> None:
        process = self.start_worker()
        path = "seeknal/transforms/worker_probe.yml"
        content = "kind: transform\nname: worker_probe\ninputs:\n  - ref: source.added\ntransform: SELECT * FROM source.added\n"
        missing = self.request(process, "missing", path, content)
        self.assertIn("unknown-node", [item["code"] for item in missing["diagnostics"]])
        first_revision = missing["index_rev"]

        added = self.project / "seeknal" / "sources" / "added.yml"
        added.write_text("kind: source\nname: added\nsource: csv\ntable: data/orders.csv\n")
        present = self.request(process, "present", path, content)
        self.assertNotIn("unknown-node", [item["code"] for item in present["diagnostics"]])
        self.assertNotEqual(first_revision, present["index_rev"])

        added.unlink()
        removed = self.request(process, "removed", path, content)
        self.assertIn("unknown-node", [item["code"] for item in removed["diagnostics"]])
        self.assertNotEqual(present["index_rev"], removed["index_rev"])

    def test_same_size_and_mtime_replacement_invalidates_cached_index(self) -> None:
        process = self.start_worker()
        content = (self.project / CLEAN_ORDERS).read_text()
        before = self.request(process, "before", CLEAN_ORDERS, content)
        self.assertNotIn("unknown-node", [item["code"] for item in before["diagnostics"]])

        source = self.project / "seeknal" / "sources" / "orders.yml"
        original = source.stat()
        replacement = source.with_suffix(".tmp")
        replacement.write_text(source.read_text().replace("name: orders", "name: orderz"))
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, source)
        current = source.stat()
        self.assertEqual((original.st_size, original.st_mtime_ns), (current.st_size, current.st_mtime_ns))
        self.assertNotEqual(
            (original.st_dev, original.st_ino, original.st_ctime_ns),
            (current.st_dev, current.st_ino, current.st_ctime_ns),
        )

        after = self.request(process, "after", CLEAN_ORDERS, content)
        self.assertIn("unknown-node", [item["code"] for item in after["diagnostics"]])


@unittest.skipUnless(PYTHON.is_file(), "Seeknal virtualenv is unavailable")
class LintClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import server

        cls.LintClient = server.LintClient

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project = copy_demo(Path(self.temporary.name))
        self.clients = []

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()
        self.temporary.cleanup()

    def client(self, **options):
        bridge = options.pop("bridge", BRIDGE)
        client = self.LintClient(
            self.project,
            python=PYTHON,
            bridge=bridge,
            environment=clean_environment,
            **options,
        )
        self.clients.append(client)
        return client

    def content(self) -> str:
        return (self.project / CLEAN_ORDERS).read_text()

    def test_start_and_crashed_worker_is_replaced(self) -> None:
        client = self.client()
        self.assertEqual([], client.diagnostics(CLEAN_ORDERS, self.content())["diagnostics"])
        first = client.worker_pid
        self.assertIsInstance(first, int)
        os.kill(first, signal.SIGKILL)
        detected = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertEqual([], detected["diagnostics"])
        self.assertNotIn("unavailable", detected)
        self.assertTrue(process_gone(first))
        self.assertNotEqual(first, client.worker_pid)

    def test_timeout_kills_worker_and_next_request_succeeds(self) -> None:
        client = self.client()
        self.assertEqual([], client.diagnostics(CLEAN_ORDERS, self.content())["diagnostics"])
        stopped = client.worker_pid
        client.timeout = 0.15
        os.kill(stopped, signal.SIGSTOP)
        timed_out = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertIn("timed out", timed_out["unavailable"])
        wait_until(lambda: process_gone(stopped))
        client.timeout = 5
        recovered = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertEqual([], recovered["diagnostics"])
        self.assertNotEqual(stopped, client.worker_pid)

    def test_idle_worker_is_stopped_and_restarted_lazily(self) -> None:
        client = self.client(idle_timeout=0.1)
        client.diagnostics(CLEAN_ORDERS, self.content())
        first = client.worker_pid
        wait_until(lambda: client.worker_pid is None, timeout=2)
        self.assertTrue(process_gone(first))
        client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertIsInstance(client.worker_pid, int)
        self.assertNotEqual(first, client.worker_pid)

    def test_rss_limit_replaces_worker_after_reply(self) -> None:
        client = self.client(rss_limit=1)
        result = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertEqual([], result["diagnostics"])
        wait_until(lambda: client.worker_pid is None)
        result = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertEqual([], result["diagnostics"])
        wait_until(lambda: client.worker_pid is None)

    def test_close_and_project_switch_reap_old_worker(self) -> None:
        first = self.client()
        first.diagnostics(CLEAN_ORDERS, self.content())
        old_pid = first.worker_pid
        first.close()
        wait_until(lambda: process_gone(old_pid))

        other_root = Path(self.temporary.name) / "other"
        other_root.mkdir()
        other = copy_demo(other_root)
        second = self.LintClient(
            other,
            python=PYTHON,
            bridge=BRIDGE,
            environment=clean_environment,
        )
        self.clients.append(second)
        content = (other / CLEAN_ORDERS).read_text()
        self.assertEqual([], second.diagnostics(CLEAN_ORDERS, content)["diagnostics"])
        self.assertNotEqual(old_pid, second.worker_pid)

    def test_worker_exits_when_owning_parent_is_sigkilled(self) -> None:
        program = (
            "import sys,time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import server\n"
            f"client=server.LintClient(server.Path({str(self.project)!r}), "
            f"python=server.Path({str(PYTHON)!r}), bridge=server.Path({str(BRIDGE)!r}), "
            "environment=server.clean_environment)\n"
            f"content=server.Path({str(self.project / CLEAN_ORDERS)!r}).read_text()\n"
            f"client.diagnostics({CLEAN_ORDERS!r}, content)\n"
            "print(client.worker_pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        parent = subprocess.Popen(
            [str(PYTHON), "-c", program],
            cwd=self.project,
            env=clean_environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert parent.stdout is not None
        line = parent.stdout.readline()
        if not line:
            self.fail(parent.stderr.read() if parent.stderr else "parent emitted no worker pid")
        worker_pid = int(line)
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)
        wait_until(lambda: process_gone(worker_pid), timeout=5)
        for stream in (parent.stdout, parent.stderr):
            if stream is not None:
                stream.close()

    def test_lint_does_not_wait_for_execution_lock(self) -> None:
        import server

        client = self.client()
        server.JOBS.execution_lock.acquire()
        try:
            started = time.monotonic()
            result = client.diagnostics(CLEAN_ORDERS, self.content())
        finally:
            server.JOBS.execution_lock.release()
        self.assertEqual([], result["diagnostics"])
        self.assertLess(time.monotonic() - started, 2)

    def test_completion_has_priority_over_queued_lint(self) -> None:
        script, entered, release = self.fake_blocking_worker()
        client = self.client(bridge=script)
        results: dict[str, dict] = {}
        threads = [
            threading.Thread(target=lambda: results.update(block=client.request("lint", {"path": "a", "content": "block"}))),
            threading.Thread(target=lambda: results.update(lint=client.request("lint", {"path": "b", "content": "lint"}))),
            threading.Thread(target=lambda: results.update(completion=client.request("completion", {"path": "c", "content": "completion"}))),
        ]
        threads[0].start()
        wait_until(entered.exists)
        threads[1].start()
        wait_until(lambda: queued(client, "b", "lint"))
        threads[2].start()
        wait_until(lambda: queued(client, "c", "completion"))
        release.write_text("go")
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertLess(results["completion"]["sequence"], results["lint"]["sequence"])

    def test_newer_version_supersedes_queued_lint_for_same_path(self) -> None:
        script, entered, release = self.fake_blocking_worker()
        client = self.client(bridge=script)
        results: dict[str, dict] = {}
        blocker = threading.Thread(
            target=lambda: results.update(block=client.request("lint", {"path": "other", "content": "block", "version": 1}))
        )
        old = threading.Thread(
            target=lambda: results.update(old=client.request("lint", {"path": "same", "content": "old", "version": 1}))
        )
        new = threading.Thread(
            target=lambda: results.update(new=client.request("lint", {"path": "same", "content": "new", "version": 2}))
        )
        blocker.start()
        wait_until(entered.exists)
        old.start()
        wait_until(lambda: queued(client, "same", "lint"))
        new.start()
        wait_until(lambda: results.get("old", {}).get("superseded"))
        release.write_text("go")
        for thread in (blocker, old, new):
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertTrue(results["old"]["superseded"])
        self.assertEqual("new", results["new"]["content"])

    def test_older_lint_arriving_behind_newer_queued_lint_is_superseded(self) -> None:
        script, entered, release = self.fake_blocking_worker()
        client = self.client(bridge=script)
        results: dict[str, dict] = {}
        blocker = threading.Thread(
            target=lambda: results.update(block=client.request("lint", {"path": "other", "content": "block"}, version=1))
        )
        new = threading.Thread(
            target=lambda: results.update(new=client.request("lint", {"path": "same", "content": "new"}, version=2))
        )
        blocker.start()
        wait_until(entered.exists)
        new.start()
        wait_until(lambda: queued(client, "same", "lint"))
        older = client.request("lint", {"path": "same", "content": "older"}, version=1)
        self.assertTrue(older["superseded"])
        release.write_text("go")
        for thread in (blocker, new):
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual("new", results["new"]["content"])

    def test_close_returns_quickly_with_in_flight_and_queued_requests(self) -> None:
        script, entered, _release = self.fake_blocking_worker()
        client = self.client(bridge=script, timeout=5)
        results: dict[str, dict] = {}
        running = threading.Thread(
            target=lambda: results.update(running=client.diagnostics("running.yml", "block")),
        )
        waiting = threading.Thread(
            target=lambda: results.update(waiting=client.diagnostics("waiting.yml", "queued")),
        )
        running.start()
        wait_until(entered.exists)
        waiting.start()
        wait_until(lambda: queued(client, "waiting.yml", "diagnostics"))

        started = time.monotonic()
        client.close()
        self.assertLess(time.monotonic() - started, 0.5)
        for thread in (running, waiting):
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.assertIn("closed", results["running"]["unavailable"])
        self.assertIn("closed", results["waiting"]["unavailable"])

    def test_configure_returns_quickly_while_request_is_in_flight(self) -> None:
        script, entered, _release = self.fake_blocking_worker()
        client = self.client(bridge=script, timeout=5)
        result: dict[str, dict] = {}
        running = threading.Thread(
            target=lambda: result.update(reply=client.diagnostics(CLEAN_ORDERS, "block")),
        )
        running.start()
        wait_until(entered.exists)

        started = time.monotonic()
        client.configure(python=PYTHON, bridge=BRIDGE, timeout=5)
        self.assertLess(time.monotonic() - started, 0.5)
        running.join(timeout=5)
        self.assertFalse(running.is_alive())
        self.assertIn("diagnostics", result["reply"])
        self.assertEqual((PYTHON, BRIDGE), (client.python, client.bridge))
        self.assertLessEqual(client._startup_retry_at, time.monotonic())

    def test_unexpected_dispatch_error_does_not_strand_later_requests(self) -> None:
        client = self.client()
        original = client._exchange
        calls = 0

        def fail_once(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("unexpected dispatch failure")
            return original(request)

        with patch.object(client, "_exchange", side_effect=fail_once):
            failed = client.diagnostics(CLEAN_ORDERS, self.content())
            self.assertIn("unexpected dispatch failure", failed["unavailable"])
            recovered = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertEqual([], recovered["diagnostics"])
        self.assertTrue(client._dispatcher.is_alive())

    def test_dead_dispatcher_is_restarted_by_next_request(self) -> None:
        client = self.client()
        original = client._exchange
        killed = False

        def stop_once(request):
            nonlocal killed
            if not killed:
                killed = True
                raise SystemExit()
            return original(request)

        with patch.object(client, "_exchange", side_effect=stop_once):
            first = client.diagnostics(CLEAN_ORDERS, self.content())
            self.assertIn("unavailable", first)
            wait_until(lambda: not client._dispatcher.is_alive())
            recovered = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertEqual([], recovered["diagnostics"])
        self.assertTrue(client._dispatcher.is_alive())

    def test_worker_stderr_is_drained_and_reported(self) -> None:
        script = Path(self.temporary.name) / "stderr_bridge.py"
        script.write_text(
            "import sys\n"
            "if sys.argv[1] == 'lint-worker':\n"
            " sys.stderr.write('distinct startup failure\\n'); sys.stderr.flush(); raise SystemExit(1)\n"
            "raise SystemExit('fallback also failed')\n"
        )
        client = self.client(bridge=script)
        result = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertIn("distinct startup failure", result["unavailable"])

    def test_startup_failure_uses_temporary_fallback_backoff(self) -> None:
        log = Path(self.temporary.name) / "actions.log"
        script = Path(self.temporary.name) / "backoff_bridge.py"
        script.write_text(
            "import runpy, sys\n"
            f"with open({str(log)!r}, 'a') as stream: stream.write(sys.argv[1] + '\\n')\n"
            "if sys.argv[1] == 'lint-worker': raise SystemExit('startup failed')\n"
            f"sys.argv[0] = {str(BRIDGE)!r}\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        client = self.client(bridge=script, startup_backoff=60)
        for version in (1, 2):
            result = client.diagnostics(CLEAN_ORDERS, self.content(), version=version)
            self.assertEqual([], result["diagnostics"])
        self.assertEqual(["lint-worker", "diagnostics", "diagnostics"], log.read_text().splitlines())

    def test_content_triggered_crash_does_not_arm_startup_backoff(self) -> None:
        script = Path(self.temporary.name) / "crash_on_content.py"
        script.write_text(
            "import os, runpy, sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import studio_lint\n"
            "real_lint = studio_lint.lint\n"
            "def lint(project, relative, content, index=None):\n"
            " if 'CRASHME' in content: os._exit(70)\n"
            " return real_lint(project, relative, content, index)\n"
            "studio_lint.lint = lint\n"
            f"sys.argv[0] = {str(BRIDGE)!r}\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        client = self.client(bridge=script, startup_backoff=60)
        self.assertEqual([], client.diagnostics(CLEAN_ORDERS, self.content())["diagnostics"])

        crashed = client.diagnostics(CLEAN_ORDERS, self.content() + "\n# CRASHME\n")
        self.assertIn("unavailable", crashed)
        self.assertLessEqual(client._startup_retry_at, time.monotonic())

        healthy = client.diagnostics(CLEAN_ORDERS, self.content())
        self.assertEqual([], healthy["diagnostics"])
        self.assertNotIn("unavailable", healthy)
        self.assertIsNotNone(client.process)

    def test_unknown_worker_exit_status_is_not_reported_as_none(self) -> None:
        client = self.client()
        process = Mock(pid=12345)
        process.wait.side_effect = subprocess.TimeoutExpired("lint-worker", 0.2)
        process.poll.return_value = None
        self.assertEqual("lint worker exited", client._worker_error(process))

    def test_queued_request_expires_before_it_is_sent(self) -> None:
        script, entered, release = self.fake_blocking_worker()
        client = self.client(bridge=script, timeout=2, queue_timeout=0.1)
        results: dict[str, dict] = {}
        blocker = threading.Thread(
            target=lambda: results.update(block=client.request("lint", {"path": "block", "content": "block"})),
        )
        queued_request = threading.Thread(
            target=lambda: results.update(queued=client.request("lint", {"path": "queued", "content": "queued"})),
        )
        blocker.start()
        wait_until(entered.exists)
        queued_request.start()
        wait_until(lambda: queued(client, "queued", "lint"))
        time.sleep(0.15)
        release.write_text("go")
        for thread in (blocker, queued_request):
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertIn("queue", results["queued"]["unavailable"])

    def test_editor_diagnostics_superseded_reply_keeps_frontend_problems(self) -> None:
        import server

        class SupersededClient:
            def configure(self, **_options) -> None:
                pass

            def diagnostics(self, *_args, **_options) -> dict:
                return {
                    "superseded": True,
                    "unavailable": "superseded by a newer lint of this file",
                }

        data = {"path": CLEAN_ORDERS, "content": self.content(), "version": 3}
        with patch.object(server, "safe_file", return_value=self.project / CLEAN_ORDERS), patch.object(
            server, "LINT", SupersededClient(),
        ):
            response = server.editor_diagnostics(data)
        self.assertTrue(response["superseded"])
        self.assertEqual("superseded by a newer lint of this file", response["unavailable"])

        program = (
            "const assert=require('node:assert/strict');"
            f"const {{nextDiagnosticsState}}=require({str(ROOT / 'app.js')!r});"
            "const previous={path:'seeknal/transforms/clean_orders.yml',items:[{code:'broken'}],"
            "contentHash:'old',stale:false,unavailable:null};"
            f"const response={json.dumps(response)};"
            "const current={path:response.path,version:response.version};"
            "const next=nextDiagnosticsState(previous,response,current);"
            "assert.equal(next.items.length,1);assert.equal(next.items[0].code,'broken');"
            "assert.match(next.unavailable,/superseded/);"
        )
        result = subprocess.run(["node", "-e", program], capture_output=True, text=True, timeout=5)
        self.assertEqual(0, result.returncode, result.stderr)

    def fake_blocking_worker(self) -> tuple[Path, Path, Path]:
        entered = Path(self.temporary.name) / "entered"
        release = Path(self.temporary.name) / "release"
        script = Path(self.temporary.name) / "fake_bridge.py"
        script.write_text(
            "import json, sys, time\n"
            f"entered = {str(entered)!r}\n"
            f"release = {str(release)!r}\n"
            "sequence = 0\n"
            "print(json.dumps({'ready': True}), flush=True)\n"
            "for line in sys.stdin:\n"
            " request = json.loads(line)\n"
            " if request.get('content') == 'block':\n"
            "  open(entered, 'w').close()\n"
            "  while not __import__('os').path.exists(release): time.sleep(.01)\n"
            " sequence += 1\n"
            " print(json.dumps({'id': request['id'], 'sequence': sequence, "
            "'content': request.get('content'), 'rss_bytes': 1}), flush=True)\n"
        )
        return script, entered, release


class LintSwitchRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import server

        cls.server = server
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.hosts = server.HOSTS
        cls.origins = server.ORIGINS
        server.HOSTS = {f"127.0.0.1:{cls.port}"}
        server.ORIGINS = {f"http://127.0.0.1:{cls.port}"}
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)
        cls.server.HOSTS = cls.hosts
        cls.server.ORIGINS = cls.origins

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        request = Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        with urlopen(request, timeout=5) as response:
            return response.status, json.load(response)

    def test_project_and_workspace_switch_routes_close_lint_client(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = copy_demo(Path(temporary.name))

        class Projects:
            def prepare_switch(self, _path):
                return project

            def probe_workspace(self, _workspace_id):
                return {"ready": True}

            def prepare_workspace_switch(self, workspace_id, _probed):
                return project, {"id": workspace_id, "path": str(project)}

            def queue_switch(self, _project) -> None:
                pass

        class Lint:
            def __init__(self) -> None:
                self.closes = 0

            def close(self) -> None:
                self.closes += 1

        lint = Lint()
        with patch.object(self.server, "PROJECTS", Projects()), patch.object(self.server, "LINT", lint):
            status, _ = self.post("/api/projects/open", {"path": str(project)})
            self.assertEqual(202, status)
            status, _ = self.post("/api/workspaces/open", {"id": "workspace-id"})
            self.assertEqual(202, status)
        self.assertEqual(2, lint.closes)


if __name__ == "__main__":
    unittest.main()
