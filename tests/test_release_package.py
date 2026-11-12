from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import build_app


class ReleasePackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "source"
        self.root.mkdir()
        for index, name in enumerate(build_app.SOURCE_FILES):
            source = self.root / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(f"source-{index}-{name}\n")
        runtime_config = self.root / ".runtime" / "runtime-config.json"
        runtime_config.parent.mkdir()
        runtime_config.write_text(
            json.dumps(
                {
                    "python": "/opt/seeknal-studio/venv/bin/python",
                    "runtime_root": "/opt/seeknal-studio",
                    "provenance": "managed-pypi",
                }
            )
        )
        demo = self.root / "demo"
        for index, name in enumerate(build_app.DEMO_FILES):
            source = demo / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(f"demo-{index}-{name}\n")
        for excluded in ("target", ".seeknal", "logs", "__pycache__"):
            directory = demo / excluded
            directory.mkdir()
            (directory / "secret").write_text("must-not-ship")
        (demo / ".env").write_text("SECRET=must-not-ship\n")
        (demo / "runtime.log").write_text("must-not-ship\n")
        (demo / "operator-credentials.txt").write_text("must-not-ship\n")
        self.webframe = Path(self.temporary.name) / "webframe"
        self.webframe.write_bytes(
            b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + b"webframe-binary"
        )
        self.webframe.chmod(0o755)
        self.runtime = SimpleNamespace(
            python=Path("/opt/seeknal-studio/venv/bin/python"),
            dist_version="2.14.0",
            provenance="managed-pypi",
        )
        self.root_patch = patch.object(build_app, "ROOT", self.root)
        self.runtime_patch = patch.object(
            build_app, "resolve_runtime", return_value=self.runtime
        )
        self.root_patch.start()
        self.runtime_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.addCleanup(self.runtime_patch.stop)

    def build(self, destination: Path) -> Path:
        return build_app.build(
            destination,
            {"SEEKNAL_WEBFRAME": str(self.webframe)},
            system="darwin",
            architecture="arm64",
        )

    def test_bundle_is_complete_versioned_and_bound_to_verified_runtime(self) -> None:
        destination = Path(self.temporary.name) / "out" / "Studio Candidate.app"
        self.assertEqual(destination, self.build(destination))
        resources = destination / "Contents" / "Resources" / "studio"
        manifest = json.loads((resources / "source-manifest.json").read_text())
        plist = plistlib.loads((destination / "Contents" / "Info.plist").read_bytes())

        self.assertEqual("1.0.0", plist["CFBundleShortVersionString"])
        self.assertEqual("1.0.0", plist["CFBundleVersion"])
        self.assertEqual("26.2", plist["LSMinimumSystemVersion"])
        self.assertEqual("unsigned-host-bound", manifest["distribution"])
        self.assertEqual("arm64", manifest["architecture"])
        self.assertEqual("2.14.0", manifest["seeknal_version"])
        self.assertEqual(set(build_app.SOURCE_FILES), set(manifest["sources"]))
        self.assertEqual(set(build_app.DEMO_FILES), set(manifest["demo_sources"]))
        for name in build_app.SOURCE_FILES:
            expected = hashlib.sha256((self.root / name).read_bytes()).hexdigest()
            self.assertEqual(expected, manifest["sources"][name])
            self.assertEqual((self.root / name).read_bytes(), (resources / name).read_bytes())
        self.assertEqual(
            hashlib.sha256(self.webframe.read_bytes()).hexdigest(),
            manifest["webframe_sha256"],
        )
        launcher = destination / "Contents" / "MacOS" / "Seeknal Studio"
        self.assertIn(str(self.runtime.python), launcher.read_text())
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", launcher.read_text())
        self.assertTrue(os.access(launcher, os.X_OK))

    def test_bundle_excludes_outputs_credentials_caches_and_logs(self) -> None:
        destination = Path(self.temporary.name) / "Studio.app"
        self.build(destination)
        demo = destination / "Contents" / "Resources" / "studio" / "demo"
        for source in build_app.DEMO_FILES:
            self.assertTrue((demo / source).is_file(), source)
        for excluded in (
            "target",
            ".seeknal",
            "logs",
            "__pycache__",
            ".env",
            "runtime.log",
            "operator-credentials.txt",
        ):
            self.assertFalse((demo / excluded).exists(), excluded)

    def test_demo_allowlist_rejects_symlink_without_reading_external_target(self) -> None:
        external = Path(self.temporary.name) / "external-secret"
        external.write_text("do-not-read-or-package")
        external.chmod(0o000)
        source = self.root / "demo" / build_app.DEMO_FILES[0]
        source.unlink()
        source.symlink_to(external)
        destination = Path(self.temporary.name) / "symlink.app"
        try:
            with self.assertRaisesRegex(build_app.BuildError, "must not contain a symlink"):
                self.build(destination)
            self.assertFalse(destination.exists())
        finally:
            external.chmod(0o600)

    def test_demo_allowlist_rejects_symlinked_parent_and_root(self) -> None:
        demo = self.root / "demo"
        external = Path(self.temporary.name) / "external-data"
        external.mkdir()
        for name in ("customers.csv", "orders.csv"):
            (external / name).write_text("external-secret\n")
        external.chmod(0o000)
        original_data = demo / "data"
        shutil.rmtree(original_data)
        original_data.symlink_to(external, target_is_directory=True)
        try:
            with self.assertRaisesRegex(build_app.BuildError, "demo path.*data"):
                self.build(Path(self.temporary.name) / "parent-symlink.app")
        finally:
            external.chmod(0o700)

        original_data.unlink()
        real_demo = self.root / "demo-real"
        demo.rename(real_demo)
        demo.symlink_to(real_demo, target_is_directory=True)
        with self.assertRaisesRegex(build_app.BuildError, "demo root"):
            self.build(Path(self.temporary.name) / "root-symlink.app")

    def test_required_source_symlink_is_rejected_without_reading_target(self) -> None:
        source = self.root / build_app.SOURCE_FILES[0]
        external = Path(self.temporary.name) / "external-source"
        external.write_text("external-secret\n")
        external.chmod(0o000)
        source.unlink()
        source.symlink_to(external)
        try:
            with self.assertRaisesRegex(build_app.BuildError, "source must not be a symlink"):
                self.build(Path(self.temporary.name) / "source-symlink.app")
        finally:
            external.chmod(0o600)

    def test_existing_destination_is_preserved(self) -> None:
        destination = Path(self.temporary.name) / "Studio.app"
        destination.mkdir()
        sentinel = destination / "do-not-overwrite"
        sentinel.write_text("original")
        with self.assertRaisesRegex(build_app.BuildError, "already exists"):
            self.build(destination)
        self.assertEqual("original", sentinel.read_text())

    def test_missing_source_runtime_or_webframe_leaves_no_partial_bundle(self) -> None:
        cases = (
            (self.root / build_app.SOURCE_FILES[0], "required Studio source"),
            (self.root / ".runtime" / "runtime-config.json", "runtime config is missing"),
            (self.webframe, "Webframe executable is missing"),
        )
        for index, (missing, message) in enumerate(cases):
            original = missing.read_bytes()
            missing.unlink()
            destination = Path(self.temporary.name) / f"missing-{index}.app"
            with self.subTest(missing=missing.name):
                with self.assertRaisesRegex(build_app.BuildError, message):
                    self.build(destination)
                self.assertFalse(destination.exists())
            missing.parent.mkdir(parents=True, exist_ok=True)
            missing.write_bytes(original)
            if missing == self.webframe:
                missing.chmod(0o755)

    def test_copy_failure_is_atomic_and_removes_staging_directory(self) -> None:
        destination = Path(self.temporary.name) / "atomic" / "Studio.app"
        real_copy = build_app.shutil.copy2
        calls = 0

        def fail_during_copy(source, target, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("simulated copy failure")
            return real_copy(source, target, *args, **kwargs)

        with patch.object(build_app.shutil, "copy2", side_effect=fail_during_copy):
            with self.assertRaisesRegex(OSError, "simulated copy failure"):
                self.build(destination)
        self.assertFalse(destination.exists())
        self.assertEqual([], list(destination.parent.glob(".Studio.app.build-*")))

    def test_platform_and_architecture_contract_fails_closed(self) -> None:
        destination = Path(self.temporary.name) / "Studio.app"
        with self.assertRaisesRegex(build_app.BuildError, "macOS only"):
            build_app.preflight(
                destination,
                {"SEEKNAL_WEBFRAME": str(self.webframe)},
                system="linux",
                architecture="arm64",
            )
        with self.assertRaisesRegex(build_app.BuildError, "arm64 only"):
            build_app.preflight(
                destination,
                {"SEEKNAL_WEBFRAME": str(self.webframe)},
                system="darwin",
                architecture="x86_64",
            )

        self.webframe.write_bytes(b"not a Mach-O executable")
        self.webframe.chmod(0o755)
        with self.assertRaisesRegex(build_app.BuildError, "thin arm64 Mach-O"):
            build_app.preflight(
                destination,
                {"SEEKNAL_WEBFRAME": str(self.webframe)},
                system="darwin",
                architecture="arm64",
            )

    def test_http_server_version_matches_release_version(self) -> None:
        import server

        self.assertEqual(
            f"SeeknalStudio/{build_app.VERSION}", server.Handler.server_version
        )


if __name__ == "__main__":
    unittest.main()
