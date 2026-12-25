from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from contextlib import redirect_stdout

import runtime_setup

ROOT = Path(__file__).resolve().parents[1]


def fake_runtime(root: Path) -> SimpleNamespace:
    return SimpleNamespace(
        python=Path(sys.executable), seeknal=root / "bin" / "seeknal", sdk_root=root / "site-packages" / "seeknal",
        module_file=root / "site-packages" / "seeknal" / "__init__.py", version="2.14.0",
        dist_version="2.14.0", provenance="managed-pypi",
    )


class RuntimeSetupBytecodeTests(unittest.TestCase):
    def test_sync_compiles_bytecode_for_the_first_graph_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = []
            with mock.patch.object(runtime_setup, "RUNTIME_DIR", root), \
                    mock.patch.object(runtime_setup, "VENV", root / "venv"), \
                    mock.patch.object(runtime_setup, "DEFAULT_CONFIG", root / "runtime-config.json"), \
                    mock.patch.object(runtime_setup, "_uv", return_value=Path("/usr/bin/uv")), \
                    mock.patch.object(runtime_setup, "_run", side_effect=lambda command, env: commands.append(command)), \
                    mock.patch.object(runtime_setup, "resolve_runtime", return_value=fake_runtime(root)), \
                    mock.patch.object(runtime_setup, "bytecode_status", return_value={"bytecode_compiled": True}), \
                    mock.patch.object(runtime_setup, "_python_version", return_value=(3, 11, 11)):
                report = runtime_setup.ensure_runtime(Path(sys.executable))
        sync = next(command for command in commands if command[1:3] == ["pip", "sync"])
        self.assertIn("--compile-bytecode", sync)
        self.assertIn("--require-hashes", sync)
        self.assertTrue(report["bytecode_compiled"])

    def test_refuses_a_python_older_than_the_lock_supports(self):
        commands = []
        with mock.patch.object(runtime_setup, "_python_version", return_value=(3, 11, 4)), \
                mock.patch.object(runtime_setup, "_uv", return_value=Path("/usr/bin/uv")), \
                mock.patch.object(runtime_setup, "_run", side_effect=lambda command, env: commands.append(command)):
            with self.assertRaisesRegex(RuntimeError, r"3\.11\.5 or newer.*3\.11\.4"):
                runtime_setup.ensure_runtime(Path(sys.executable))
        self.assertEqual([], commands)

    def test_refuses_python_3_12(self):
        with mock.patch.object(runtime_setup, "_python_version", return_value=(3, 12, 0)):
            with self.assertRaisesRegex(RuntimeError, r"3\.11\.5 or newer.*3\.12\.0"):
                runtime_setup.ensure_runtime(Path(sys.executable))

    def test_rebuilds_a_runtime_made_with_an_older_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            venv = root / "venv"
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("")
            source = Path(sys.executable)
            commands = []
            versions = {source: (3, 11, 11), venv / "bin" / "python": (3, 11, 4)}
            with mock.patch.object(runtime_setup, "RUNTIME_DIR", root), \
                    mock.patch.object(runtime_setup, "VENV", venv), \
                    mock.patch.object(runtime_setup, "DEFAULT_CONFIG", root / "runtime-config.json"), \
                    mock.patch.object(runtime_setup, "_uv", return_value=Path("/usr/bin/uv")), \
                    mock.patch.object(runtime_setup, "_run", side_effect=lambda command, env: commands.append(command)), \
                    mock.patch.object(runtime_setup, "resolve_runtime", return_value=fake_runtime(root)), \
                    mock.patch.object(runtime_setup, "bytecode_status", return_value={"bytecode_compiled": True}), \
                    mock.patch.object(runtime_setup, "_python_version", side_effect=lambda python: versions[python]):
                runtime_setup.ensure_runtime(source)
            self.assertEqual([str(Path("/usr/bin/uv")), "venv", "--python", str(source), str(venv)], commands[0])
            self.assertFalse((venv / "bin" / "python").exists())

    def test_unreadable_python_version_is_a_clear_error(self):
        with mock.patch.object(runtime_setup.subprocess, "run", side_effect=OSError("exec format error")):
            with self.assertRaisesRegex(RuntimeError, "cannot read the Python version"):
                runtime_setup._python_version(Path("/not/python"))

    def test_python_version_reads_the_interpreter(self):
        self.assertEqual(tuple(sys.version_info[:3]), runtime_setup._python_version(Path(sys.executable)))

    def test_remote_hosts_ask_for_a_supported_python(self):
        self.assertIn('PYTHON_VERSION = ">=3.11.5,<3.12"', (ROOT / "remote_host.py").read_text())

    def test_remote_hosts_compile_bytecode_too(self):
        self.assertIn('"--compile-bytecode"', (ROOT / "remote_host.py").read_text())

    def test_bytecode_status_counts_modules_without_cache_files(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "pkg"
            package.mkdir()
            for name in ("a.py", "b.py"):
                (package / name).write_text("value = 1\n")
            status = runtime_setup.bytecode_status(Path(sys.executable), Path(directory))
            self.assertEqual({"bytecode_compiled": False, "modules_without_bytecode": 2, "modules": 2}, status)
            # -I ignores a PYTHONPYCACHEPREFIX, like the status probe itself.
            subprocess.run([sys.executable, "-I", "-m", "py_compile", *(str(package / name) for name in ("a.py", "b.py"))], check=True)
            status = runtime_setup.bytecode_status(Path(sys.executable), Path(directory))
            self.assertEqual({"bytecode_compiled": True, "modules_without_bytecode": 0, "modules": 2}, status)

    def test_check_reports_missing_bytecode_and_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = fake_runtime(Path(directory))
            status = {"bytecode_compiled": False, "modules_without_bytecode": 900, "modules": 1000}
            output = io.StringIO()
            with mock.patch.object(sys, "argv", ["runtime_setup.py", "--check"]), \
                    mock.patch.object(runtime_setup, "resolve_runtime", return_value=runtime), \
                    mock.patch.object(runtime_setup, "bytecode_status", return_value=status), \
                    redirect_stdout(output):
                code = runtime_setup.main()
        report = json.loads(output.getvalue())
        self.assertEqual(1, code)
        self.assertFalse(report["bytecode_compiled"])
        self.assertIn("rerun python3 runtime_setup.py", report["warning"])


if __name__ == "__main__":
    unittest.main()
