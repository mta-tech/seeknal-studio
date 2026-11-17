"""The app-bundled runtime resolves only to itself and reaches every SDK child."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

import runtime_resolver
from runtime_resolver import (
    RuntimeIdentity,
    RuntimeResolutionError,
    distributions_digest,
    find_uv,
    locked_pins,
    resolve_runtime,
    runtime_identity,
)


ROOT = Path(__file__).resolve().parents[1]
PINS = ["duckdb==1.4.4", "seeknal==2.14.0"]
DIGEST = distributions_digest(PINS)


class BundledRuntimeResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.resources = self.root / "Seeknal Studio.app" / "Contents" / "Resources"
        self.studio = self.resources / "studio"
        self.runtime_root = self.resources / "runtime"
        self.python_home = self.runtime_root / "python"
        self.python = self.python_home / "bin" / "python3.11"
        self.tools = self.runtime_root / "tools"
        self.python.parent.mkdir(parents=True)
        self.python.write_text("#!/bin/sh\n")
        self.python.chmod(0o755)
        self.tools.mkdir()
        for name in ("uv", "seeknal"):
            (self.tools / name).write_text("#!/bin/sh\n")
            (self.tools / name).chmod(0o755)
        self.lock = self.studio / "requirements-runtime.lock.txt"
        self.lock.parent.mkdir(parents=True)
        self.lock.write_text(
            "".join(f"{pin} \\\n    --hash=sha256:{'0' * 64}\n" for pin in PINS)
        )
        self.config = self.studio / ".runtime" / "runtime-config.json"
        self.write_config()

    def write_config(self, **changes) -> None:
        payload = {
            "schema_version": 2,
            "kind": "bundled",
            "runtime_root": "../../runtime",
            "python": "python/bin/python3.11",
            "uv": "tools/uv",
            "seeknal_shim": "tools/seeknal",
            "lock_sha256": hashlib.sha256(self.lock.read_bytes()).hexdigest(),
            "distributions_sha256": DIGEST,
            "distribution_count": len(PINS),
            "expected_seeknal_version": "2.14.0",
        }
        payload.update(changes)
        self.config.parent.mkdir(exist_ok=True)
        self.config.write_text(json.dumps(payload))

    def identity(self, **changes) -> RuntimeIdentity:
        prefix = changes.pop("prefix", self.python_home)
        module = changes.pop("module_file", prefix / "lib/python3.11/site-packages/seeknal/__init__.py")
        values = {
            "python": self.python,
            "seeknal": prefix / "bin" / "seeknal",
            "sdk_root": module.parent,
            "module_file": module,
            "version": "2.14.0",
            "dist_version": "2.14.0",
            "prefix": prefix,
            "distributions_sha256": DIGEST,
            "distribution_count": len(PINS),
        }
        values.update(changes)
        return RuntimeIdentity(**values)

    def resolve(self, environ=None, identity=None):
        with mock.patch.object(
            runtime_resolver, "runtime_identity", return_value=identity or self.identity()
        ) as identify:
            runtime = resolve_runtime(config_path=self.config, environ=environ or {})
        identify.assert_called_once_with(self.python)
        return runtime

    def assert_rejected(self, pattern: str, environ=None, identity=None) -> None:
        with mock.patch.object(
            runtime_resolver, "runtime_identity", return_value=identity or self.identity()
        ):
            with self.assertRaisesRegex(RuntimeResolutionError, pattern):
                resolve_runtime(config_path=self.config, environ=environ or {})

    def test_bundled_config_resolves_inside_contents_resources(self) -> None:
        runtime = self.resolve()
        lock_sha256 = hashlib.sha256(self.lock.read_bytes()).hexdigest()
        self.assertEqual("bundled", runtime.kind)
        self.assertEqual(f"bundled:{lock_sha256[:16]}", runtime.provenance)
        self.assertEqual(self.python, runtime.python)
        self.assertEqual(self.runtime_root, runtime.runtime_root)
        self.assertEqual(self.tools / "uv", runtime.uv)
        self.assertEqual(self.tools, runtime.tools_dir)
        self.assertEqual(lock_sha256, runtime.lock_sha256)
        self.assertEqual(str(self.tools / "uv"), find_uv({"PATH": "/usr/bin:/bin"}, runtime))

    def test_default_config_of_an_app_copy_selects_bundled_mode(self) -> None:
        with mock.patch.object(runtime_resolver, "ROOT", self.studio), \
                mock.patch.object(runtime_resolver, "DEFAULT_CONFIG", self.config), \
                mock.patch.object(runtime_resolver, "LOCK", self.lock), \
                mock.patch.object(runtime_resolver, "runtime_identity", return_value=self.identity()):
            runtime = resolve_runtime(environ={})
        self.assertEqual("bundled", runtime.kind)

    def test_service_started_by_launch_py_resolves_the_bundled_runtime(self) -> None:
        # The production path: an app copy, its default config, and the
        # SEEKNAL_RUNTIME_PYTHON launch.py hands to server.py.
        with mock.patch.object(runtime_resolver, "ROOT", self.studio), \
                mock.patch.object(runtime_resolver, "DEFAULT_CONFIG", self.config), \
                mock.patch.object(runtime_resolver, "LOCK", self.lock), \
                mock.patch.object(
                    runtime_resolver, "runtime_identity", return_value=self.identity()
                ) as identify:
            launcher_view = resolve_runtime(environ={})
            service_view = resolve_runtime(
                environ={"SEEKNAL_RUNTIME_PYTHON": str(launcher_view.python)}
            )
        self.assertEqual([mock.call(self.python)] * 2, identify.call_args_list)
        self.assertEqual(launcher_view, service_view)
        self.assertEqual("bundled", service_view.kind)
        self.assertEqual(self.python, service_view.python)
        self.assertEqual(self.runtime_root, service_view.runtime_root)
        self.assertEqual(self.tools / "uv", service_view.uv)

    def test_absolute_paths_are_rejected(self) -> None:
        for key, value in (
            ("python", str(self.python)),
            ("uv", str(self.tools / "uv")),
            ("seeknal_shim", str(self.tools / "seeknal")),
            ("runtime_root", str(self.runtime_root)),
        ):
            with self.subTest(key=key):
                self.write_config(**{key: value})
                self.assert_rejected("must be relative")

    def test_parent_escapes_are_rejected(self) -> None:
        for key, value in (
            ("python", "python/../../outside/python3.11"),
            ("uv", "tools/../../uv"),
            ("seeknal_shim", "../tools/seeknal"),
            ("runtime_root", "../../runtime/../.."),
        ):
            with self.subTest(key=key):
                self.write_config(**{key: value})
                self.assert_rejected("must not contain '..'")

    def test_runtime_root_outside_contents_resources_is_rejected(self) -> None:
        outside = self.resources.parent / "runtime"
        shutil.copytree(self.runtime_root, outside)
        self.write_config(runtime_root="../../../runtime")
        self.assert_rejected("runtime root escapes")
        self.write_config(runtime_root="../../../Resources")
        self.assert_rejected("runtime root escapes")

    def test_python_outside_the_python_home_is_rejected(self) -> None:
        self.write_config(python="tools/uv")
        self.assert_rejected("python escapes")

    def test_symlinked_python_or_python_home_is_rejected(self) -> None:
        outside = self.root / "outside-python"
        outside.mkdir()
        (outside / "python3.11").write_text("#!/bin/sh\n")
        self.python.unlink()
        self.python.symlink_to(outside / "python3.11")
        self.assert_rejected("contains a symlink")

        self.python.unlink()
        shutil.move(str(self.python_home), str(self.root / "real-home"))
        self.python_home.symlink_to(self.root / "real-home", target_is_directory=True)
        self.assert_rejected("contains a symlink")

    def test_identity_prefix_python_and_module_must_be_the_bundled_runtime(self) -> None:
        other = self.root / "other-python"
        self.assert_rejected("prefix mismatch", identity=self.identity(prefix=other))
        self.assert_rejected(
            "identified another python", identity=self.identity(python=other / "bin" / "python3.11")
        )
        self.assert_rejected(
            "module is outside",
            identity=self.identity(module_file=other / "site-packages/seeknal/__init__.py"),
        )

    def test_lock_sha_mismatch_is_rejected(self) -> None:
        self.lock.write_text(self.lock.read_text() + "# drift\n")
        self.assert_rejected("lock sha256 mismatch")

    def test_distribution_digest_or_count_mismatch_is_rejected(self) -> None:
        self.assert_rejected(
            "distributions do not match",
            identity=self.identity(distributions_sha256=distributions_digest(["seeknal==2.14.0"])),
        )
        self.assert_rejected(
            "distributions do not match", identity=self.identity(distribution_count=len(PINS) + 1)
        )

    def test_unsupported_seeknal_version_is_rejected(self) -> None:
        self.assert_rejected(
            r"expected 2\.14\.0, got 2\.13\.0.*bundled:",
            identity=self.identity(version="2.13.0", dist_version="2.13.0"),
        )
        self.write_config(expected_seeknal_version="2.13.0")
        self.assert_rejected("expects Seeknal 2.13.0")

    def test_bundled_tools_must_be_regular_executable_files(self) -> None:
        uv = self.tools / "uv"
        uv.unlink()
        self.assert_rejected("uv is missing or not executable")
        uv.write_text("#!/bin/sh\n")
        uv.chmod(0o644)
        self.assert_rejected("uv is missing or not executable")
        uv.unlink()
        (self.root / "user-uv").write_text("#!/bin/sh\n")
        (self.root / "user-uv").chmod(0o755)
        uv.symlink_to(self.root / "user-uv")
        self.assert_rejected("uv must not be a symlink")
        uv.unlink()
        uv.write_text("#!/bin/sh\n")
        uv.chmod(0o755)
        (self.tools / "seeknal").chmod(0o644)
        self.assert_rejected("seeknal shim is missing or not executable")
        self.write_config(uv="python/bin/python3.11")
        self.assert_rejected("uv must live in")

    def test_runtime_python_override_must_be_the_bundled_python(self) -> None:
        runtime = self.resolve(environ={"SEEKNAL_RUNTIME_PYTHON": str(self.python)})
        self.assertEqual("bundled", runtime.kind)
        for other in ("/usr/bin/python3", str(ROOT / ".runtime" / "venv" / "bin" / "python")):
            with self.subTest(override=other):
                self.assert_rejected(
                    "must be the bundled runtime python",
                    environ={"SEEKNAL_RUNTIME_PYTHON": other},
                )

    def test_signal_and_config_overrides_are_ignored_in_bundled_mode(self) -> None:
        elsewhere = self.root / "elsewhere.json"
        elsewhere.write_text(json.dumps({"python": "/usr/bin/python3"}))
        runtime = self.resolve(
            environ={
                "SEEKNAL_SIGNAL": "/workspace/signal",
                "SEEKNAL_STUDIO_RUNTIME_CONFIG": str(elsewhere),
            }
        )
        self.assertEqual("bundled", runtime.kind)
        self.assertEqual(self.python, runtime.python)

    def test_distribution_count_must_be_a_positive_int(self) -> None:
        for value in (str(len(PINS)), float(len(PINS)), len(PINS) + 0.9, True, 0, -1, None):
            with self.subTest(distribution_count=value):
                self.write_config(distribution_count=value)
                self.assert_rejected("distribution_count must be a positive integer")

    def test_digests_must_be_lowercase_hex_sha256(self) -> None:
        lock_sha256 = hashlib.sha256(self.lock.read_bytes()).hexdigest()
        for key, good in (("lock_sha256", lock_sha256), ("distributions_sha256", DIGEST)):
            for value in (good.upper(), good[:63], good + "0", "g" * 64, int(good, 16), None):
                with self.subTest(key=key, value=value):
                    self.write_config(**{key: value})
                    self.assert_rejected(f"{key} must be 64 lowercase hex characters")

    def test_nul_byte_in_a_config_path_is_a_resolution_error(self) -> None:
        for key, value in (
            ("runtime_root", "../../runtime\0x"),
            ("python", "python/bin/python3.11\0x"),
            ("uv", "tools/uv\0x"),
            ("seeknal_shim", "tools/seeknal\0x"),
        ):
            with self.subTest(key=key):
                self.write_config(**{key: value})
                self.assert_rejected("must not contain a NUL byte")

    def test_unknown_schema_and_kind_are_rejected(self) -> None:
        # Outside an app copy a schema-3 file is not a bundled config, so it
        # reaches the dev branch, whose schema check rejects it.
        self.write_config(schema_version=3)
        self.assert_rejected("unsupported runtime config schema 3")
        self.write_config(kind="system")
        self.assert_rejected("unknown kind")

    def test_schema_version_must_be_exactly_the_int_two(self) -> None:
        for value in (True, 2.0, "2"):
            with self.subTest(schema_version=value):
                self.write_config(schema_version=value)
                self.assert_rejected("unsupported runtime config schema")

    def test_schema_two_config_outside_an_app_layout_is_rejected(self) -> None:
        elsewhere = self.root / "checkout" / ".runtime" / "runtime-config.json"
        elsewhere.parent.mkdir(parents=True)
        elsewhere.write_text(self.config.read_text())
        with mock.patch.object(runtime_resolver, "runtime_identity") as identify:
            with self.assertRaisesRegex(RuntimeResolutionError, "must live in Contents/Resources/studio"):
                resolve_runtime(config_path=elsewhere, environ={})
        identify.assert_not_called()

    def test_symlinked_tools_or_runtime_directory_is_rejected(self) -> None:
        real_tools = self.root / "real-tools"
        shutil.move(str(self.tools), str(real_tools))
        self.tools.symlink_to(real_tools, target_is_directory=True)
        self.assert_rejected("uv path contains a symlink")
        self.tools.unlink()
        shutil.move(str(real_tools), str(self.tools))

        real_runtime = self.root / "real-runtime"
        shutil.move(str(self.runtime_root), str(real_runtime))
        self.runtime_root.symlink_to(real_runtime, target_is_directory=True)
        self.assert_rejected("contains a symlink")

    def test_dev_config_with_schema_two_is_not_accepted_through_the_env(self) -> None:
        # SEEKNAL_STUDIO_RUNTIME_CONFIG feeds only the dev branch, which never
        # reads a schema-2 (bundled) config, even one in a valid app layout.
        with mock.patch.object(runtime_resolver, "runtime_identity") as identify:
            with self.assertRaisesRegex(RuntimeResolutionError, "unsupported runtime config schema 2"):
                resolve_runtime(environ={"SEEKNAL_STUDIO_RUNTIME_CONFIG": str(self.config)})
        identify.assert_not_called()


class AppBundleLayoutTests(unittest.TestCase):
    """Inside <name>.app/Contents/Resources/studio only a valid bundled config counts."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.studio = Path(temporary.name).resolve() / "Seeknal Studio.app" / "Contents" / "Resources" / "studio"
        self.config = self.studio / ".runtime" / "runtime-config.json"
        self.config.parent.mkdir(parents=True)
        self.lock = self.studio / "requirements-runtime.lock.txt"
        self.lock.write_text("seeknal==2.14.0\n")
        for patcher in (
            mock.patch.object(runtime_resolver, "ROOT", self.studio),
            mock.patch.object(runtime_resolver, "DEFAULT_CONFIG", self.config),
            mock.patch.object(runtime_resolver, "LOCK", self.lock),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_fails_closed(self, pattern: str) -> None:
        dev_python = ROOT / ".runtime" / "venv" / "bin" / "python"
        for environ in (
            {"SEEKNAL_RUNTIME_PYTHON": str(dev_python)},
            {"SEEKNAL_SIGNAL": "/workspace/signal"},
            {"SEEKNAL_STUDIO_RUNTIME_CONFIG": str(ROOT / ".runtime" / "runtime-config.json")},
            {},
        ):
            with self.subTest(environ=sorted(environ)):
                with mock.patch.object(runtime_resolver, "runtime_identity") as identify:
                    with self.assertRaisesRegex(RuntimeResolutionError, pattern):
                        resolve_runtime(environ=environ)
                identify.assert_not_called()

    def test_missing_config_never_falls_back_to_dev_overrides(self) -> None:
        self.assert_fails_closed("bundled runtime config is missing or unreadable")

    def test_corrupt_or_non_utf8_config_fails_closed(self) -> None:
        for content in (b'{"schema_version": 2,', b"\xff\xfe not json", b""):
            with self.subTest(content=content):
                self.config.write_bytes(content)
                self.assert_fails_closed("bundled runtime config is missing or unreadable")

    def test_non_object_config_fails_closed(self) -> None:
        self.config.write_text("[2]")
        self.assert_fails_closed("must be schema 2, got None")

    def test_dev_schema_config_inside_a_bundle_fails_closed(self) -> None:
        self.config.write_text(json.dumps({
            "schema_version": 1,
            "python": str(ROOT / ".runtime" / "venv" / "bin" / "python"),
            "runtime_root": str(ROOT / ".runtime"),
        }))
        self.assert_fails_closed("must be schema 2, got 1")
        self.config.write_text(json.dumps({"schema_version": True}))
        self.assert_fails_closed("must be schema 2, got True")

    def test_explicit_foreign_config_is_refused_inside_a_bundle(self) -> None:
        with self.assertRaisesRegex(RuntimeResolutionError, "only accepts its own runtime config"):
            resolve_runtime(config_path=ROOT / ".runtime" / "runtime-config.json", environ={})


class RuntimeIdentityDistributionTests(unittest.TestCase):
    def test_dev_runtime_identity_digest_equals_the_lock_digest(self) -> None:
        python = ROOT / ".runtime" / "venv" / "bin" / "python"
        if not python.is_file():
            self.skipTest("no dev runtime; run runtime_setup.py first")
        actual = runtime_identity(python)
        pins = locked_pins(runtime_resolver.LOCK)
        self.assertEqual(len(pins), actual.distribution_count)
        self.assertEqual(distributions_digest(pins), actual.distributions_sha256)

    def test_locked_pins_are_normalized_name_version_pairs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "lock.txt"
            lock.write_text(
                "# comment\n"
                "Typing_Extensions==4.16.0 \\\n    --hash=sha256:" + "0" * 64 + "\n"
                "    # via seeknal\n"
                "zope.interface==7.0 ; python_version >= '3.9' \\\n"
            )
            self.assertEqual(
                ["typing-extensions==4.16.0", "zope-interface==7.0"], locked_pins(lock)
            )
        # Every unindented, uncommented lock line is one pin.
        text = runtime_resolver.LOCK.read_text(encoding="utf-8")
        self.assertEqual(
            len(re.findall(r"^[^\s#]", text, re.MULTILINE)), len(locked_pins(runtime_resolver.LOCK))
        )


class BundledChildEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tools = self.root / "Seeknal Studio.app" / "Contents" / "Resources" / "runtime" / "tools"
        self.tools.mkdir(parents=True)
        for name in ("uv", "seeknal"):
            (self.tools / name).write_text("#!/bin/sh\n")
            (self.tools / name).chmod(0o755)
        self.python = self.tools.parent / "python" / "bin" / "python3.11"

    # PYTHONEXECUTABLE and __PYVENV_LAUNCHER__ move sys.prefix even under -I;
    # PYTHONPLATLIBDIR moves the stdlib of an interpreter run without -E.
    HOSTILE = {
        "PYTHONEXECUTABLE": "/elsewhere/bin/python3.11",
        "__PYVENV_LAUNCHER__": "/elsewhere/bin/python3.11",
        "PYTHONPLATLIBDIR": "/elsewhere/lib",
        "PYTHONWARNINGS": "error::elsewhere.Warning",
        "PYTHONINSPECT": "1",
        "PYTHONPYCACHEPREFIX": "/elsewhere/pycache",
        "VIRTUAL_ENV": "/elsewhere/venv",
    }
    ALLOWED = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}

    def assert_no_python_selection(self, child: dict) -> None:
        self.assertEqual([], sorted(set(self.HOSTILE) & set(child)))
        self.assertEqual(
            [], sorted(name for name in child if name.startswith("PYTHON")
                       and name not in runtime_resolver.PYTHON_ENV_ALLOWED)
        )
        self.assertEqual("1", child["PYTHONUNBUFFERED"])

    def test_clean_environment_drops_python_selectors_in_both_modes(self) -> None:
        import server

        bundled = mock.Mock(kind="bundled", tools_dir=self.tools, uv=self.tools / "uv")
        dev = mock.Mock(kind="dev", tools_dir=None, uv=None)
        for runtime in (bundled, dev):
            with self.subTest(kind=runtime.kind), mock.patch.dict(os.environ, {
                "HOME": str(self.root), "PATH": "/usr/bin:/bin", "PYTHONUNBUFFERED": "1",
                **self.HOSTILE, **self.ALLOWED,
            }, clear=True), mock.patch.object(server, "RUNTIME", runtime), \
                    mock.patch.object(server, "PYTHON", self.python):
                child = server.clean_environment()
            self.assert_no_python_selection(child)
            for name, value in self.ALLOWED.items():
                self.assertEqual(value, child[name])

    def test_repl_and_agent_children_drop_python_selectors(self) -> None:
        from agent_runtime import AgentRuntime
        from repl_service import ReplService

        project = self.root / "project"
        project.mkdir()
        (project / "seeknal_project.yml").write_text("name: test\n")
        service = ReplService(
            project, self.python, ROOT / "repl_worker.py",
            lambda: {"PATH": "/usr/bin:/bin", "PYTHONUNBUFFERED": "1", **self.HOSTILE, **self.ALLOWED},
            threading.Lock(),
        )
        self.addCleanup(service.close)
        worker = self.root / "worker.py"
        worker.write_text("")
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "HOME": str(self.root),
                                          **self.HOSTILE, **self.ALLOWED}, clear=True):
            repl = service._child_environment()
            agent = AgentRuntime(project, self.python, worker, sdk_root=self.root,
                                 config_path=self.root / "agent.json")._child_environment()
        self.assert_no_python_selection(repl)
        self.assertEqual(self.ALLOWED, {name: repl[name] for name in self.ALLOWED})
        self.assert_no_python_selection(agent)

    def test_clean_environment_puts_only_bundled_tools_first(self) -> None:
        import server

        bundled = mock.Mock(kind="bundled", tools_dir=self.tools, uv=self.tools / "uv")
        user_uv = self.root / "home" / ".local" / "bin" / "uv"
        user_uv.parent.mkdir(parents=True)
        user_uv.write_text("#!/bin/sh\n")
        user_uv.chmod(0o755)
        with mock.patch.dict(os.environ, {
            "HOME": str(self.root / "home"),
            "PATH": f"{user_uv.parent}:/usr/bin:/bin",
            "UV_PYTHON": "unverified-system-python",
            "UV_INDEX_URL": "https://packages.example.test/simple",
            "UV_SYSTEM_PYTHON": "1",
            "UV_BREAK_SYSTEM_PACKAGES": "1",
        }, clear=True), mock.patch.object(server, "RUNTIME", bundled), \
                mock.patch.object(server, "PYTHON", self.python):
            child = server.clean_environment()
        path = child["PATH"].split(os.pathsep)
        self.assertEqual(str(self.tools), path[0])
        self.assertEqual([f"{user_uv.parent}", "/usr/bin", "/bin"], path[1:])
        self.assertEqual({"uv", "seeknal"}, set(os.listdir(path[0])))
        self.assertEqual(str(self.tools / "uv"), shutil.which("uv", path=child["PATH"]))
        self.assertEqual(str(self.tools / "seeknal"), shutil.which("seeknal", path=child["PATH"]))
        self.assertEqual(str(self.python), child["UV_PYTHON"])
        self.assertEqual("never", child["UV_PYTHON_DOWNLOADS"])
        self.assertEqual("https://packages.example.test/simple", child["UV_INDEX_URL"])
        self.assertEqual("1", child["PYTHONDONTWRITEBYTECODE"])
        self.assertEqual("1", child["PYTHONNOUSERSITE"])
        self.assertNotIn("UV_SYSTEM_PYTHON", child)
        self.assertNotIn("UV_BREAK_SYSTEM_PACKAGES", child)

    def test_agent_child_environment_is_minimal_without_user_site_or_bytecode(self) -> None:
        from agent_runtime import AgentRuntime

        project = self.root / "project"
        project.mkdir()
        worker = self.root / "worker.py"
        worker.write_text("")
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "HOME": str(self.root)}, clear=True):
            dev = AgentRuntime(project, Path(sys.executable), worker, signal_root=self.root,
                               config_path=self.root / "agent.json")._child_environment()
            bundled = AgentRuntime(project, self.python, worker, sdk_root=self.root,
                                   config_path=self.root / "agent.json")._child_environment()
        # The draft-only agent never spawns seeknal or uv, so it gets no tools.
        for child in (dev, bundled):
            self.assertEqual("1", child["PYTHONDONTWRITEBYTECODE"])
            self.assertEqual("1", child["PYTHONNOUSERSITE"])
            self.assertEqual("/usr/bin:/bin", child["PATH"])
            self.assertNotIn("UV_PYTHON", child)

    def test_repl_child_environment_disables_bytecode_and_keeps_bundled_path(self) -> None:
        from repl_service import ReplService

        project = self.root / "project"
        project.mkdir()
        (project / "seeknal_project.yml").write_text("name: test\n")
        bundled_path = os.pathsep.join([str(self.tools), "/usr/bin", "/bin"])
        service = ReplService(
            project,
            self.python,
            ROOT / "repl_worker.py",
            lambda: {"PATH": bundled_path, "UV_PYTHON": str(self.python),
                     "PYTHONDONTWRITEBYTECODE": "0", "PYTHONNOUSERSITE": "0"},
            threading.Lock(),
        )
        self.addCleanup(service.close)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True):
            child = service._child_environment()
        self.assertEqual("1", child["PYTHONDONTWRITEBYTECODE"])
        self.assertEqual("1", child["PYTHONNOUSERSITE"])
        self.assertEqual(bundled_path, child["PATH"])
        self.assertEqual(str(self.python), child["UV_PYTHON"])


if __name__ == "__main__":
    unittest.main()
