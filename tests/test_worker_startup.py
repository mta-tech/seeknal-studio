"""A stalled readiness handshake must leave time for diagnostics fallback."""
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


class StartupDeadlineTests(unittest.TestCase):
    def test_hung_startup_falls_back_and_backs_off_within_original_deadline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = root / "actions"
            bridge = root / "bridge.py"
            bridge.write_text(
                "import json, sys, time\n"
                f"with open({str(log)!r}, 'a') as output: output.write(sys.argv[1] + '\\n')\n"
                "if sys.argv[1] == 'lint-worker': time.sleep(60)\n"
                "else: print(json.dumps({'diagnostics': [], 'fallback': True}))\n"
            )
            client = server.LintClient(root, python=Path(sys.executable), bridge=bridge,
                                       timeout=1, startup_backoff=60)
            try:
                started = time.monotonic()
                first = client.diagnostics("seeknal/test.yml", "kind: transform")
                elapsed = time.monotonic() - started
                self.assertTrue(first.get("fallback"), first)
                self.assertLess(elapsed, 1.2)
                self.assertIsNone(client.worker_pid)
                second = client.diagnostics("seeknal/test.yml", "kind: transform")
                self.assertTrue(second.get("fallback"), second)
                completion = client.request("completion", {"path": "seeknal/test.yml", "content": ""})
                self.assertIn("unavailable", completion)
                self.assertEqual(["lint-worker", "diagnostics", "diagnostics"],
                                 log.read_text().splitlines())
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
