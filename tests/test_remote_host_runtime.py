"""The runtime's discovered uv must also be available to Python pipeline jobs."""
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

import remote_host


class RemoteHostRuntimeEnvironmentTests(unittest.TestCase):
    def child_environment(self, root, path, uv):
        process = Mock(pid=12345)
        process.poll.return_value = 0
        with patch.dict(os.environ, {"PATH": path, "ATLAS_API_URL": "configured-governance", "UV_PYTHON": "unverified-system-python"}, clear=True), \
                patch.object(remote_host, "CACHE", root / "cache"), \
                patch.object(remote_host, "_uv", return_value=uv), \
                patch.object(remote_host, "_read_token", return_value="test-session-token" * 3), \
                patch.object(remote_host, "_project_lock", return_value=(Mock(), {})), \
                patch.object(remote_host.signal, "signal"), \
                patch.object(remote_host.threading, "Thread"), \
                patch.object(remote_host.subprocess, "Popen", return_value=process) as start, \
                redirect_stderr(io.StringIO()):
            self.assertEqual(1, remote_host.serve(str(root / "project"), "/runtime/bin/python"))
        return start.call_args.kwargs["env"]

    def test_discovered_uv_is_available_without_reordering_existing_path_or_governance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "local-bin" / "uv"
            binary.parent.mkdir()
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o700)
            original = "/usr/bin:/bin"
            child = self.child_environment(root, original, str(binary))
            self.assertEqual(str(binary), shutil.which("uv", path=child["PATH"]))
            self.assertTrue(child["PATH"].startswith(original + os.pathsep))
            self.assertEqual("configured-governance", child["ATLAS_API_URL"])
            self.assertEqual("/runtime/bin/python", child["UV_PYTHON"])

    def test_existing_uv_parent_is_not_duplicated_and_missing_uv_keeps_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parent = root / "local-bin"
            original = str(parent) + ":/usr/bin:/bin"
            self.assertEqual(original, self.child_environment(root, original, str(parent / "uv"))["PATH"])
            self.assertEqual(original, self.child_environment(root, original, None)["PATH"])


if __name__ == "__main__":
    unittest.main()
