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


class RemoteHostRuntimeBuildTests(unittest.TestCase):
    def ensure(self, root, marker):
        runtime_root = root / "cache" / "runtimes" / remote_host.hashlib.sha256(remote_host.LOCK.read_bytes()).hexdigest()[:16]
        (runtime_root / "venv" / "bin").mkdir(parents=True)
        (runtime_root / "venv" / "bin" / "python").write_text("")
        if marker is not None:
            (runtime_root / ".complete").write_text(marker)
        with patch.object(remote_host, "CACHE", root / "cache"), \
                patch.object(remote_host, "_uv", return_value="/usr/bin/uv"), \
                patch.object(remote_host, "_seeknal_version", return_value=remote_host.SEEKNAL_VERSION), \
                patch.object(remote_host.subprocess, "run") as run, \
                redirect_stderr(io.StringIO()), patch("sys.stdout", io.StringIO()):
            self.assertEqual(0, remote_host.ensure_runtime())
        return run, (runtime_root / ".complete").read_text()

    def test_runtime_built_before_bytecode_compilation_is_synced_again(self):
        for marker in (remote_host.SEEKNAL_VERSION + "\n", None):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as temporary:
                run, written = self.ensure(Path(temporary), marker)
                sync = run.call_args_list[-1].args[0]
                self.assertEqual(["pip", "sync"], sync[1:3])
                self.assertIn("--compile-bytecode", sync)
                self.assertEqual(remote_host.COMPLETE_MARKER, written)

    def test_compiled_runtime_is_reused(self):
        with tempfile.TemporaryDirectory() as temporary:
            run, written = self.ensure(Path(temporary), remote_host.COMPLETE_MARKER)
        run.assert_not_called()
        self.assertEqual(remote_host.COMPLETE_MARKER, written)


if __name__ == "__main__":
    unittest.main()
