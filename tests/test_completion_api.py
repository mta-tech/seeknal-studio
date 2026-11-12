"""Completion uses the same project, request, and local-access boundaries as lint."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

PATH = "seeknal/transforms/clean_orders.yml"


class CompletionApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = (Path(self.temporary.name) / "demo").resolve()
        shutil.copytree(ROOT / "demo", self.project,
                        ignore=shutil.ignore_patterns("target", "logs", ".seeknal", "__pycache__"))
        self.content = "kind: transform\nname: example\ninputs:\n  - ref: source.orders\ntransform: |\n  SELECT o. FROM source.orders o\n"
        self.body = {"path": PATH, "content": self.content, "version": 9,
                     "position": {"line": 5, "character": 11}}
        self.client = server.LintClient(self.project)
        self.addCleanup(self.client.close)
        self.project_patch = patch.object(server, "PROJECT", self.project)
        self.project_patch.start()
        self.addCleanup(self.project_patch.stop)
        self.client_patch = patch.object(server, "LINT", self.client)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)

    def test_completion_with_execution_lock_and_worker_recovery(self):
        with server.JOBS.execution_lock:
            result = server.editor_completion(self.body)
        self.assertEqual(9, result["version"])
        self.assertEqual(PATH, result["path"])
        self.assertEqual(hashlib.sha256(self.content.encode()).hexdigest(), result["content_sha256"])
        self.assertIn("amount", [item["label"] for item in result["items"]], result)
        self.assertNotIn("unavailable", result)
        process = self.client.process
        self.assertIsNotNone(process)
        assert process is not None
        process.kill()
        process.wait(timeout=3)
        again = server.editor_completion(self.body)
        self.assertEqual(result["items"], again["items"])

    def test_invalid_inputs_are_rejected_before_worker_dispatch(self):
        invalid = [
            {"path": "../outside.yml"}, {"path": "/tmp/outside.yml"},
            {"path": "README.md"}, {"version": True}, {"content": 4},
            {"content": "a" * (server.MAX_BODY + 1)}, {"position": None},
            {"position": {"line": True, "character": 1}},
            {"position": {"line": -1, "character": 0}},
            {"position": {"line": 100, "character": 0}},
            {"position": {"line": 0, "character": 100}},
            {"content": "😀", "position": {"line": 0, "character": 1}},
        ]
        with patch.object(self.client, "request") as request:
            for replacement in invalid:
                with self.subTest(replacement=list(replacement)):
                    with self.assertRaises(ValueError):
                        server.editor_completion({**self.body, **replacement})
            request.assert_not_called()

    def test_worker_rejects_invalid_positions_and_continues(self):
        positions = [None, False, {}, {"line": True, "character": 0},
                     {"line": -1, "character": 0}, {"line": 0, "character": "1"}]
        messages = [dict(self.body, action="completion", id=index, position=position)
                    for index, position in enumerate(positions)]
        messages.append(dict(self.body, action="completion", id="valid"))
        result = subprocess.run(
            [str(server.PYTHON), str(server.BRIDGE), "lint-worker", str(self.project)],
            input="".join(json.dumps(message) + "\n" for message in messages),
            env=server.clean_environment(), capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual({"ready": True}, replies[0])
        for index, reply in enumerate(replies[1:-1]):
            self.assertEqual(index, reply["id"])
            self.assertIn("position", reply["error"])
            self.assertNotIn("items", reply)
        self.assertEqual("valid", replies[-1]["id"])
        self.assertIn("amount", [item["label"] for item in replies[-1]["items"]])

    def test_unavailable_keeps_response_bound_to_original_buffer(self):
        with patch.object(self.client, "request", return_value={"unavailable": "worker closed"}):
            result = server.editor_completion(self.body)
        self.assertEqual([], result["items"])
        self.assertEqual("worker closed", result["unavailable"])
        self.assertEqual((PATH, 9), (result["path"], result["version"]))

    def test_route_requires_token_and_origin_and_does_not_cache(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        with patch.object(server, "HOSTS", {f"127.0.0.1:{port}"}), \
                patch.object(server, "ORIGINS", {base}), \
                patch.object(server, "ACCESS_TOKEN", "test-only-completion-token"):
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                for token, origin in ((None, base), ("wrong", base), ("test-only-completion-token", "https://outside.invalid")):
                    headers = {"Content-Type": "application/json", "Origin": origin}
                    if token:
                        headers["X-Seeknal-Studio-Token"] = token
                    with self.assertRaises(HTTPError) as denied:
                        urlopen(Request(base + "/api/completion", data=json.dumps(self.body).encode(), headers=headers))
                    self.assertEqual(403, denied.exception.code)
                    denied.exception.close()
                with patch.object(self.client, "request", return_value={"items": [], "context": None}):
                    headers = {"Content-Type": "application/json", "Origin": base,
                               "X-Seeknal-Studio-Token": "test-only-completion-token"}
                    with urlopen(Request(base + "/api/completion", data=json.dumps(self.body).encode(), headers=headers)) as response:
                        self.assertEqual(200, response.status)
                        self.assertEqual("no-store", response.headers["Cache-Control"])
                        self.assertEqual(9, json.load(response)["version"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
