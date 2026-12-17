"""A real scoped SDK run must not inherit the mutually exclusive --full flag."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen
from trusted_server import trust_own_project

ROOT = Path(__file__).resolve().parents[1]


class ScopedRunTests(unittest.TestCase):
    def test_real_full_then_scoped_run_succeeds(self):
        synthetic_environment = {key: value for key, value in os.environ.items()
                                 if key not in {"ATLAS_API_URL", "ATLAS_PORTAL_URL"}}
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, synthetic_environment, clear=True):
            project = (Path(temporary) / "project").resolve()
            shutil.copytree(ROOT / "demo", project,
                            ignore=shutil.ignore_patterns("target", ".seeknal", "logs", ".omc", "__pycache__"))
            previous = os.environ.get("SEEKNAL_STUDIO_PROJECT")
            os.environ["SEEKNAL_STUDIO_PROJECT"] = str(project)
            try:
                spec = importlib.util.spec_from_file_location("studio_scoped_run_server", ROOT / "server.py")
                module = importlib.util.module_from_spec(spec)
                assert spec.loader is not None
                spec.loader.exec_module(module)
                trust_own_project(module)
            finally:
                if previous is None:
                    os.environ.pop("SEEKNAL_STUDIO_PROJECT", None)
                else:
                    os.environ["SEEKNAL_STUDIO_PROJECT"] = previous
            try:
                store = module.JobStore()
                module.JOBS = store
                httpd = module.ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
                port = httpd.server_address[1]
                module.HOSTS = {f"127.0.0.1:{port}"}
                module.ORIGINS = {f"http://127.0.0.1:{port}"}
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()

                def preview(node):
                    try:
                        response = urlopen(f"http://127.0.0.1:{port}/api/preview?node={node}", timeout=15)
                    except HTTPError as error:
                        response = error
                    with response:
                        return response.code, json.load(response)

                for node in (None, "transform.clean_orders"):
                    job = store.create("run", node=node)
                    deadline = time.monotonic() + 60
                    while time.monotonic() < deadline:
                        result = store.get(job["id"])
                        if result["status"] in {"succeeded", "failed", "cancelled"}:
                            break
                        time.sleep(.05)
                    self.assertEqual("succeeded", result["status"], result.get("logs"))
                    self.assertEqual(0, result["exit_code"])
                    if node is None:
                        self.assertTrue(store.is_fresh())
                        self.assertEqual(200, preview("transform.customer_ltv")[0])
                    else:
                        self.assertFalse(store.is_fresh())
                        self.assertTrue(store.is_fresh(node))
                        self.assertEqual(200, preview(node)[0])
                        status, stale = preview("transform.customer_ltv")
                        self.assertEqual(409, status)
                        self.assertEqual([], stale["rows"])
                self.assertTrue((project / "target/intermediate/transform_clean_orders.parquet").is_file())
                restarted = module.JobStore()
                self.assertFalse(restarted.is_fresh())
                self.assertTrue(restarted.is_fresh("transform.clean_orders"))

                state = project / "target/run_state.json"
                original = state.read_bytes()
                state.write_bytes(original + b"\n")
                self.assertFalse(store.is_fresh("transform.clean_orders"))
                self.assertEqual(409, preview("transform.clean_orders")[0])
                state.write_bytes(original)

                # Cancel a queued execution before it can start; the scoped
                # receipt must not reappear after a service restart.
                store.jobs["queued-control"] = {"id": "queued-control", "action": "run", "status": "queued"}
                store.cancel("queued-control")
                self.assertFalse(store.is_fresh("transform.clean_orders"))
                self.assertFalse(module.JobStore().is_fresh("transform.clean_orders"))

                # With no successful-full receipt, a scoped execution still
                # proves only its selected node, never the whole project.
                store = module.JobStore()
                module.JOBS = store
                for node, expected in (("source.orders", "succeeded"), ("transform.clean_orders", "failed")):
                    if expected == "failed":
                        definition = project / "seeknal/transforms/clean_orders.yml"
                        definition.write_text(definition.read_text().replace("o.amount", "o.definitely_missing"))
                    job = store.create("run", node=node)
                    deadline = time.monotonic() + 60
                    while time.monotonic() < deadline:
                        result = store.get(job["id"])
                        if result["status"] in {"succeeded", "failed", "cancelled"}:
                            break
                        time.sleep(.05)
                    self.assertEqual(expected, result["status"], result.get("logs"))
                    self.assertFalse(store.is_fresh())
                    if expected == "succeeded":
                        self.assertTrue(store.is_fresh(node))
                        self.assertEqual(200, preview(node)[0])
                        self.assertEqual(409, preview("transform.clean_orders")[0])
                    else:
                        self.assertFalse(store.is_fresh("source.orders"))
                        self.assertFalse(module.JobStore().is_fresh("source.orders"))
            finally:
                if "httpd" in locals():
                    httpd.shutdown()
                    httpd.server_close()
                    thread.join(timeout=3)
                module.LINT.close()
                module.REPL.close()
                module.AGENT.close()
                module.PROJECTS.close()


if __name__ == "__main__":
    unittest.main()
