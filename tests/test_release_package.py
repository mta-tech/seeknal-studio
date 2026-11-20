from __future__ import annotations

import functools
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import build_app
import macos_signing
import runtime_resolver
from runtime_resolver import RuntimeIdentity, distributions_digest


REPO_ROOT = build_app.ROOT
REAL_COMPILE_LAUNCHER = build_app.compile_launcher
REAL_COMMAND_OUTPUT = build_app.command_output
REAL_SOURCE_GIT_STATE = build_app.source_git_state
DEVELOPER_ID = "Developer ID Application: Example Corp (ABCDE12345)"
INFO_PLIST_KEYS = {
    "CFBundleName",
    "CFBundleDisplayName",
    "CFBundleIdentifier",
    "CFBundleExecutable",
    "CFBundlePackageType",
    "CFBundleShortVersionString",
    "CFBundleVersion",
    "CFBundleInfoDictionaryVersion",
    "CFBundleDevelopmentRegion",
    "CFBundleIconFile",
    "LSApplicationCategoryType",
    "LSMinimumSystemVersion",
    "NSHighResolutionCapable",
    "NSDocumentsFolderUsageDescription",
    "NSDesktopFolderUsageDescription",
    "NSDownloadsFolderUsageDescription",
    "NSNetworkVolumesUsageDescription",
    "NSRemovableVolumesUsageDescription",
    "NSLocalNetworkUsageDescription",
}
_LAUNCHER_CACHE = tempfile.TemporaryDirectory(prefix="seeknal-launcher-test-")


def tearDownModule() -> None:
    _LAUNCHER_CACHE.cleanup()


@functools.lru_cache(maxsize=None)
def compiled_launcher() -> tuple[Path, dict] | None:
    """The real launcher compiled once from the checkout, or None without clang."""
    recipe = REPO_ROOT / build_app.LAUNCHER_BUILDER
    if not (recipe.is_file() and (recipe.parent / "launcher.c").is_file()):
        return None
    if subprocess.run(
        ["/usr/bin/xcrun", "--sdk", "macosx", "--find", "clang"],
        capture_output=True, env={"PATH": "/usr/bin:/bin"},
    ).returncode != 0:
        return None
    output = Path(_LAUNCHER_CACHE.name) / "launcher"
    with patch.object(build_app, "ROOT", REPO_ROOT):
        facts = REAL_COMPILE_LAUNCHER(output, workdir=Path(_LAUNCHER_CACHE.name) / "include")
    return output, facts


def require_launcher(test: unittest.TestCase) -> Path:
    compiled = compiled_launcher()
    if compiled is None:
        test.skipTest("packaging/macos/launcher or the Command Line Tools clang is unavailable")
    return compiled[0]


ARM64_MACHO = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01"
X86_64_MACHO = b"\xcf\xfa\xed\xfe\x07\x00\x00\x01"
RUNTIME_MANIFEST_KEYS = {
    "kind",
    "python_build",
    "python_version",
    "python_sha256",
    "libpython_sha256",
    "lock_sha256",
    "distributions_sha256",
    "distribution_count",
    "seeknal_version",
    "uv_version",
    "uv_sha256",
    "tree_sha256",
    "file_count",
    "max_macho_minos",
    "bytecode",
    "build_host",
}


def macho_with_minos(*versions: tuple[int, int, int], platform_id: int = 1) -> bytes:
    commands = b"".join(
        struct.pack("<IIIIII", 0x32, 24, platform_id, (major << 16) | (minor << 8) | patch, 0, 0)
        for major, minor, patch in versions
    )
    header = struct.pack(
        "<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, len(versions), len(commands), 0, 0
    )
    return header + commands


def fake_stage_runtime(staging_runtime, python_build, uv, lock, *, cache_dir=None):
    """Stand in for uv sync/compileall with a tiny standalone-shaped tree."""
    python = staging_runtime / "python" / "bin" / "python3.11"
    python.parent.mkdir(parents=True)
    python.write_bytes((python_build / "bin" / "python3.11").read_bytes())
    python.chmod(0o755)
    library = staging_runtime / "python" / "lib" / "libpython3.11.dylib"
    library.parent.mkdir()
    library.write_bytes(b"libpython")
    tools = staging_runtime / "tools"
    tools.mkdir()
    shutil.copyfile(uv, tools / "uv")
    (tools / "seeknal").write_text(build_app.SEEKNAL_SHIM)
    for tool in tools.iterdir():
        tool.chmod(0o755)
    lock_sha256 = build_app.sha256(lock)
    pins = build_app.locked_pins(lock)
    build_app.write_runtime_config(
        lock.parent / ".runtime" / "runtime-config.json",
        lock_sha256=lock_sha256,
        distributions_sha256=distributions_digest(pins),
        distribution_count=len(pins),
    )
    runtime = SimpleNamespace(dist_version="2.14.0", provenance=f"bundled:{lock_sha256[:16]}")
    return runtime, {
        "kind": "bundled",
        "python_build": python_build.name,
        "lock_sha256": lock_sha256,
        "distributions_sha256": distributions_digest(pins),
        "distribution_count": len(pins),
        "seeknal_version": "2.14.0",
        "max_macho_minos": "15.0",
        "bytecode": build_app.BYTECODE_MODE,
    }


def fake_command_output(argv, environment=None):
    if argv[-1] == "--version":
        return "uv 0.9.18 (test)"
    return build_app.PYTHON_VERSION


def fake_compile_launcher(output, *, workdir):
    """Install the once-compiled real launcher, or a minimal Mach-O without clang."""
    compiled = compiled_launcher()
    if compiled is None:
        output.write_bytes(macho_with_minos((15, 0, 0)))
        return {"compiler": "fake", "compiled_sha256": build_app.sha256(output)}
    shutil.copyfile(compiled[0], output)
    return dict(compiled[1])


class FakeSigning:
    """codesign stand-in: nested signing appends a marker, the seal writes CodeResources."""

    MARKER = b"\0signed"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def sign_bundle(self, app, identity, entitlements_dir, **options):
        macos_signing.check_release_identity(options["bundle_id"], identity)
        manifest = app / "Contents" / "Resources" / "studio" / "source-manifest.json"
        self.calls.append(("sign", {"identity": identity, "manifest_exists": manifest.exists(), **options}))
        signed = [
            app / "Contents" / "Resources" / "runtime" / "python" / "bin" / "python3.11",
            app / "Contents" / "Resources" / "runtime" / "tools" / "uv",
            app / "Contents" / "Resources" / "studio" / "bin" / "webframe",
        ]
        for path in signed:
            path.write_bytes(path.read_bytes() + self.MARKER)
        return [macos_signing.SignTarget(path, "helper") for path in signed]

    def seal_bundle(self, app, identity, entitlements_dir, **options):
        manifest = app / "Contents" / "Resources" / "studio" / "source-manifest.json"
        self.calls.append(("seal", {"identity": identity, "manifest_exists": manifest.exists(), **options}))
        seal = app / "Contents" / "_CodeSignature" / "CodeResources"
        seal.parent.mkdir()
        seal.write_bytes(b"<plist/>")

    WRITTEN = "python/dlopen-check-output"

    def check_libraries_load(self, app, python, **options):
        manifest = app / "Contents" / "Resources" / "studio" / "source-manifest.json"
        self.calls.append(("dlopen", {"python": python, "manifest_exists": manifest.exists(), **options}))
        # Stands in for anything the staged interpreter could write while it
        # runs; the recorded runtime digests must include it.
        (app / "Contents" / "Resources" / "runtime" / self.WRITTEN).write_text("written by the check\n")
        return {"dlopen_checked": 2, "load_order_retried": ["Contents/Resources/runtime/python/lib/libdemo.dylib"]}

    def verify_signatures(self, app, entitlements_dir, **options):
        self.calls.append(("verify", options))
        return {"verified": True}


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
        (self.root / build_app.LOCK_NAME).write_text(
            "seeknal==2.14.0 \\\n    --hash=sha256:" + "0" * 64 + "\n"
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
        self.webframe.write_bytes(ARM64_MACHO + b"webframe-binary")
        self.webframe.chmod(0o755)
        self.python_build = Path(self.temporary.name) / build_app.PYTHON_BUILD_NAME
        (self.python_build / "bin").mkdir(parents=True)
        (self.python_build / "lib").mkdir()
        (self.python_build / "bin" / "python3.11").write_bytes(ARM64_MACHO + b"python")
        (self.python_build / "bin" / "python3.11").chmod(0o755)
        (self.python_build / "lib" / "libpython3.11.dylib").write_bytes(b"libpython")
        self.uv = Path(self.temporary.name) / "uv"
        self.uv.write_bytes(ARM64_MACHO + b"uv-binary")
        self.uv.chmod(0o755)
        launcher_dir = self.root / build_app.LAUNCHER_BUILDER.parent
        launcher_dir.mkdir(parents=True)
        for name in ("build_launcher.py", "launcher.c"):
            source = REPO_ROOT / build_app.LAUNCHER_BUILDER.parent / name
            if source.is_file():
                shutil.copyfile(source, launcher_dir / name)
            else:  # the recipe is only exercised by the real-compile test
                (launcher_dir / name).write_text("")
        shutil.copytree(REPO_ROOT / build_app.ENTITLEMENTS_DIR, self.root / build_app.ENTITLEMENTS_DIR)
        (self.root / build_app.APP_ICON).write_bytes(b"icns\0\0\0\x10fake-icon")
        self.signing = FakeSigning()
        for patcher in (
            patch.object(build_app, "ROOT", self.root),
            patch.object(build_app, "stage_runtime", side_effect=fake_stage_runtime),
            patch.object(build_app, "command_output", side_effect=fake_command_output),
            patch.object(build_app, "compile_launcher", side_effect=fake_compile_launcher),
            patch.object(macos_signing, "sign_bundle", side_effect=self.signing.sign_bundle),
            patch.object(macos_signing, "seal_bundle", side_effect=self.signing.seal_bundle),
            patch.object(macos_signing, "verify_signatures", side_effect=self.signing.verify_signatures),
            patch.object(macos_signing, "check_libraries_load", side_effect=self.signing.check_libraries_load),
            patch.object(build_app, "source_git_state", return_value={"head": "a" * 40, "dirty": True}),
            patch.object(build_app, "resolve_runtime", side_effect=lambda config_path, environ: SimpleNamespace(
                runtime_root=Path(os.path.realpath(config_path.parents[2] / "runtime"))
            )),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, destination: Path, **options) -> Path:
        return build_app.build(
            destination,
            {"SEEKNAL_WEBFRAME": str(self.webframe)},
            system="darwin",
            architecture="arm64",
            python_build=self.python_build,
            uv=self.uv,
            **options,
        )

    def preflight(self, **overrides) -> dict:
        arguments = {
            "system": "darwin",
            "architecture": "arm64",
            "python_build": self.python_build,
            "uv": self.uv,
            **overrides,
        }
        return build_app.preflight(
            Path(self.temporary.name) / "preflight.app",
            {"SEEKNAL_WEBFRAME": str(self.webframe)},
            **arguments,
        )

    def test_bundle_is_complete_versioned_and_carries_relocatable_runtime(self) -> None:
        require_launcher(self)
        destination = Path(self.temporary.name) / "out" / "Studio Candidate.app"
        # The real recipe, from the copy under the fake checkout.
        with patch.object(build_app, "compile_launcher", side_effect=REAL_COMPILE_LAUNCHER):
            self.assertEqual(destination, self.build(destination))
        resources = destination / "Contents" / "Resources" / "studio"
        manifest = json.loads((resources / "source-manifest.json").read_text())
        plist = plistlib.loads((destination / "Contents" / "Info.plist").read_bytes())

        self.assertEqual(INFO_PLIST_KEYS, set(plist))
        self.assertNotIn("NSHumanReadableCopyright", plist)
        self.assertEqual("1.0.0", plist["CFBundleShortVersionString"])
        self.assertEqual("1.0.0", plist["CFBundleVersion"])
        self.assertEqual("15.0", plist["LSMinimumSystemVersion"])
        self.assertEqual("tech.mta.seeknal.studio", plist["CFBundleIdentifier"])
        self.assertEqual("Seeknal Studio", plist["CFBundleExecutable"])
        self.assertEqual("AppIcon", plist["CFBundleIconFile"])
        self.assertEqual("public.app-category.developer-tools", plist["LSApplicationCategoryType"])
        for key in INFO_PLIST_KEYS:
            if key.endswith("UsageDescription"):
                self.assertTrue(plist[key].startswith("Seeknal Studio "), key)
        self.assertEqual(2, manifest["schema_version"])
        self.assertEqual("tech.mta.seeknal.studio", manifest["bundle_id"])
        self.assertEqual("unsigned-adhoc-bundled-runtime", manifest["distribution"])
        self.assertEqual("macOS 15.0+", manifest["platform"])
        self.assertRegex(manifest["verified_on"], r"^macOS \d+\.\d+")
        self.assertEqual("arm64", manifest["architecture"])
        self.assertEqual("2.14.0", manifest["seeknal_version"])
        self.assertTrue(manifest["runtime_provenance"].startswith("bundled:"))
        self.assertEqual(set(build_app.SOURCE_FILES), set(manifest["sources"]))
        self.assertEqual(set(build_app.DEMO_FILES), set(manifest["demo_sources"]))
        for name in build_app.SOURCE_FILES:
            expected = hashlib.sha256((self.root / name).read_bytes()).hexdigest()
            self.assertEqual(expected, manifest["sources"][name])
            self.assertEqual((self.root / name).read_bytes(), (resources / name).read_bytes())
        self.assertEqual(
            hashlib.sha256(self.webframe.read_bytes()).hexdigest(),
            manifest["webframe_input_sha256"],
        )
        packaged_webframe = resources / "bin" / "webframe"
        self.assertEqual(self.webframe.read_bytes() + FakeSigning.MARKER, packaged_webframe.read_bytes())
        self.assertEqual(build_app.sha256(packaged_webframe), manifest["webframe_packaged_sha256"])
        icon = destination / "Contents" / "Resources" / "AppIcon.icns"
        self.assertEqual((self.root / build_app.APP_ICON).read_bytes(), icon.read_bytes())
        self.assertEqual(build_app.sha256(icon), manifest["icon_sha256"])
        config = resources / ".runtime" / "runtime-config.json"
        self.assertEqual(build_app.sha256(config), manifest["runtime_config_sha256"])
        runtime = manifest["runtime"]
        self.assertTrue(RUNTIME_MANIFEST_KEYS.issubset(runtime), RUNTIME_MANIFEST_KEYS - set(runtime))
        self.assertEqual("uv 0.9.18 (test)", runtime["uv_version"])
        self.assertEqual(build_app.PYTHON_VERSION, runtime["python_version"])
        self.assertEqual({"os", "arch"}, set(runtime["build_host"]))
        self.assertEqual(build_app.sha256(resources / build_app.LOCK_NAME), runtime["lock_sha256"])
        # Digests describe the signed bytes, not what stage_runtime produced.
        runtime_root = destination / "Contents" / "Resources" / "runtime"
        python = runtime_root / "python" / "bin" / "python3.11"
        self.assertTrue(python.read_bytes().endswith(FakeSigning.MARKER))
        self.assertEqual(build_app.sha256(python), runtime["python_sha256"])
        self.assertEqual(build_app.sha256(runtime_root / "tools" / "uv"), runtime["uv_sha256"])
        self.assertEqual(
            list(build_app.tree_sha256(runtime_root)), [runtime["tree_sha256"], runtime["file_count"]]
        )

        signing = manifest["signing"]
        self.assertEqual("ad-hoc", signing["identity"])
        self.assertTrue(signing["hardened_runtime"])
        self.assertFalse(signing["timestamp"])
        self.assertEqual(3, signing["signed_files"])
        self.assertEqual(
            {"launcher.plist", "python.plist", "uv.plist", "webframe.plist"}, set(signing["entitlements"])
        )
        self.assertEqual(
            {"dlopen_checked": 2, "load_order_retried": ["Contents/Resources/runtime/python/lib/libdemo.dylib"]},
            signing["dlopen"],
        )
        self.assertEqual({"head": "a" * 40, "dirty": True}, manifest["git"])
        # Nested code is signed and its libraries loaded before the manifest is
        # written (so the load-order retries are in it), the seal after.
        self.assertEqual(["sign", "dlopen", "seal", "verify"], [name for name, _ in self.signing.calls])
        sign, dlopen, seal, verify = (options for _, options in self.signing.calls)
        self.assertEqual((False, False), (sign["manifest_exists"], sign["seal"]))
        self.assertFalse(dlopen["manifest_exists"])
        self.assertTrue(seal["manifest_exists"])
        self.assertEqual(("-", "tech.mta.seeknal.studio"), (seal["identity"], seal["bundle_id"]))
        loaded_python = Path(dlopen["python"])
        self.assertEqual(
            "Contents/Resources/runtime/python/bin/python3.11",
            loaded_python.relative_to(loaded_python.parents[5]).as_posix(),
        )
        self.assertIsNone(verify["python"])
        # The runtime digests come after the library check and before the seal:
        # they cover what the check wrote, and the sealed tree matches them.
        self.assertTrue((runtime_root / FakeSigning.WRITTEN).is_file())
        self.assertEqual(
            list(build_app.tree_sha256(runtime_root)), [runtime["tree_sha256"], runtime["file_count"]]
        )
        self.assertTrue((destination / "Contents" / "_CodeSignature" / "CodeResources").is_file())

        launcher = destination / "Contents" / "MacOS" / "Seeknal Studio"
        self.assertEqual(macos_signing.MH_EXECUTE, macos_signing.macho_filetype(launcher))
        self.assertEqual([(15, 0, 0)], build_app.macho_minos(launcher))
        self.assertEqual(build_app.sha256(launcher), manifest["launcher"]["compiled_sha256"])
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertEqual("15.0", manifest["bundle_max_macho_minos"])
        tools = destination / "Contents" / "Resources" / "runtime" / "tools"
        self.assertEqual({"uv", "seeknal"}, {path.name for path in tools.iterdir()})

    def test_launcher_config_and_manifest_are_free_of_host_paths(self) -> None:
        destination = Path(self.temporary.name) / "Studio.app"
        self.build(destination)
        contents = destination / "Contents"
        resources = contents / "Resources" / "studio"
        # The compiled launcher may carry bytes that are not text.
        launcher = (contents / "MacOS" / "Seeknal Studio").read_bytes().decode("latin-1")
        owned = {
            "launcher": launcher,
            "config": (resources / ".runtime" / "runtime-config.json").read_text(),
            "manifest": (resources / "source-manifest.json").read_text(),
            "shim": (contents / "Resources" / "runtime" / "tools" / "seeknal").read_text(),
        }
        for label, text in owned.items():
            with self.subTest(file=label):
                self.assertNotIn("/Users", text)
                self.assertNotIn(str(self.root), text)
                self.assertNotIn(str(Path.home()), text)
                self.assertNotIn(self.temporary.name, text)
                self.assertNotIn("miniconda", text)

        config = json.loads(owned["config"])
        self.assertEqual(2, config["schema_version"])
        self.assertEqual("bundled", config["kind"])
        self.assertEqual("../../runtime", config["runtime_root"])
        for key in ("python", "uv", "seeknal_shim"):
            self.assertFalse(os.path.isabs(config[key]), key)
            self.assertNotIn("..", Path(config[key]).parts, key)
        self.assertEqual(len(build_app.locked_pins(self.root / build_app.LOCK_NAME)), config["distribution_count"])
        self.assertEqual("2.14.0", config["expected_seeknal_version"])

    def test_bundle_contains_no_symlinks(self) -> None:
        destination = Path(self.temporary.name) / "Studio.app"
        self.build(destination)
        self.assertEqual([], [path for path in destination.rglob("*") if path.is_symlink()])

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

    def test_missing_source_python_build_or_webframe_leaves_no_partial_bundle(self) -> None:
        cases = (
            (self.root / build_app.SOURCE_FILES[0], "required Studio source"),
            (self.python_build / "bin" / "python3.11", "requires a real file"),
            (self.uv, "uv executable is missing"),
            (self.webframe, "Webframe executable is missing"),
            (self.root / build_app.APP_ICON, "app icon is missing: packaging/macos/AppIcon.icns"),
            (self.root / build_app.LAUNCHER_BUILDER.parent / "launcher.c", "launcher source is missing"),
            (self.root / build_app.ENTITLEMENTS_DIR / "python.plist", "entitlements file is missing"),
        )
        for index, (missing, message) in enumerate(cases):
            original = missing.read_bytes()
            mode = missing.stat().st_mode
            missing.unlink()
            destination = Path(self.temporary.name) / f"missing-{index}.app"
            with self.subTest(missing=missing.name):
                with self.assertRaisesRegex(build_app.BuildError, message):
                    self.build(destination)
                self.assertFalse(destination.exists())
            missing.write_bytes(original)
            missing.chmod(mode)

    def test_placeholder_bundle_id_refuses_a_real_signing_identity_before_staging(self) -> None:
        for bundle_id in (macos_signing.PLACEHOLDER_BUNDLE_ID, "dev.seeknal.studio.local", "com.example.placeholder"):
            destination = Path(self.temporary.name) / "release" / "Studio.app"
            with self.subTest(bundle_id=bundle_id):
                with self.assertRaisesRegex(build_app.BuildError, "refusing to sign with placeholder bundle id"):
                    self.build(destination, bundle_id=bundle_id, sign_identity=DEVELOPER_ID)
                self.assertFalse(destination.parent.exists())
        self.assertEqual([], list(Path(self.temporary.name).rglob(".*.build-*")))
        self.assertEqual([], self.signing.calls)
        # The guard lives in macos_signing too, so a direct call cannot skip it.
        with self.assertRaisesRegex(macos_signing.SigningError, "placeholder bundle id"):
            macos_signing.check_release_identity(macos_signing.PLACEHOLDER_BUNDLE_ID, DEVELOPER_ID)
        # A release id may be signed for real; ad-hoc and unsigned need no release id.
        build_app.check_release_identity("com.example.studio", DEVELOPER_ID)
        for identity in ("-", None):
            build_app.check_release_identity(macos_signing.PLACEHOLDER_BUNDLE_ID, identity)

    def test_release_bundle_id_accepts_developer_id_and_ad_hoc(self) -> None:
        self.assertEqual("tech.mta.seeknal.studio", macos_signing.RELEASE_BUNDLE_ID)
        for identity in ("Apple Development: Jane Doe (FGHIJ67890)", DEVELOPER_ID, "-", None):
            with self.subTest(identity=identity):
                macos_signing.check_release_identity("tech.mta.seeknal.studio", identity)
                build_app.check_release_identity(macos_signing.RELEASE_BUNDLE_ID, identity)

    def test_invalid_bundle_ids_are_rejected_for_every_identity(self) -> None:
        for bundle_id in ("foo", "a..b", ".dev.seeknal", "dev.seeknal.", "dev seeknal.studio", "dev/seeknal.x"):
            for identity in ("-", None, DEVELOPER_ID):
                with self.subTest(bundle_id=bundle_id, identity=identity):
                    with self.assertRaisesRegex(build_app.BuildError, "not a reverse-DNS identifier"):
                        build_app.check_release_identity(bundle_id, identity)
        with self.assertRaisesRegex(build_app.BuildError, "not a reverse-DNS identifier"):
            self.build(Path(self.temporary.name) / "bad-id.app", bundle_id="foo")

    def test_unsigned_debug_build_records_no_signing_and_skips_codesign(self) -> None:
        destination = Path(self.temporary.name) / "unsigned.app"
        self.build(destination, sign_identity=None)
        manifest = json.loads(
            (destination / "Contents" / "Resources" / "studio" / "source-manifest.json").read_text()
        )
        self.assertEqual("unsigned-bundled-runtime", manifest["distribution"])
        self.assertEqual(
            {"identity": "none", "hardened_runtime": False, "timestamp": False, "signed_files": 0,
             "entitlements": {}, "dlopen": {}},
            manifest["signing"],
        )
        self.assertEqual([], self.signing.calls)
        self.assertFalse((destination / "Contents" / "_CodeSignature").exists())

    def test_no_hardened_runtime_is_passed_through_and_recorded(self) -> None:
        destination = Path(self.temporary.name) / "soft.app"
        self.build(destination, hardened_runtime=False)
        manifest = json.loads(
            (destination / "Contents" / "Resources" / "studio" / "source-manifest.json").read_text()
        )
        self.assertFalse(manifest["signing"]["hardened_runtime"])
        self.assertEqual(
            [False] * 3, [options["hardened_runtime"] for name, options in self.signing.calls if name != "dlopen"]
        )

    def test_webframe_or_launcher_above_the_minimum_system_fails_the_build(self) -> None:
        self.webframe.write_bytes(macho_with_minos((26, 0, 0)))
        destination = Path(self.temporary.name) / "new-webframe.app"
        with self.assertRaisesRegex(build_app.BuildError, "macOS 26.0, above LSMinimumSystemVersion 15.0"):
            self.build(destination)
        self.assertFalse(destination.exists())
        self.webframe.write_bytes(ARM64_MACHO + b"webframe-binary")

        def new_launcher(output, *, workdir):
            output.write_bytes(macho_with_minos((15, 4, 0)))
            return {"compiled_sha256": build_app.sha256(output)}

        with patch.object(build_app, "compile_launcher", side_effect=new_launcher):
            with self.assertRaisesRegex(build_app.BuildError, "macOS 15.4, above LSMinimumSystemVersion"):
                self.build(Path(self.temporary.name) / "new-launcher.app")
        self.assertEqual([], list(Path(self.temporary.name).glob(".*.app.build-*")))

    def test_a_library_that_fails_to_load_fails_the_build_before_the_manifest(self) -> None:
        destination = Path(self.temporary.name) / "unloadable" / "Studio.app"
        failure = macos_signing.SigningError("1 signed libraries failed to load: libfoo.dylib: rejected")
        with patch.object(macos_signing, "check_libraries_load", side_effect=failure):
            with self.assertRaisesRegex(build_app.BuildError, "failed to load: libfoo.dylib"):
                self.build(destination)
        self.assertEqual(["sign"], [name for name, _ in self.signing.calls])
        self.assertFalse(destination.exists())

    def test_git_state_is_read_from_the_checkout_or_absent(self) -> None:
        with patch.object(build_app, "command_output", side_effect=REAL_COMMAND_OUTPUT):
            state = REAL_SOURCE_GIT_STATE(REPO_ROOT)
            # The fake checkout of these tests is no git repository.
            outside = REAL_SOURCE_GIT_STATE(self.root)
        self.assertIsNotNone(state)
        self.assertRegex(state["head"], r"^[0-9a-f]{40}$")
        self.assertIsInstance(state["dirty"], bool)
        self.assertIsNone(outside)

    def test_every_identity_kind_has_a_distribution_name(self) -> None:
        for identity in (None, "-", DEVELOPER_ID, "Apple Development: Jane (X)", "Apple Distribution: Co (Y)", "Co"):
            with self.subTest(identity=identity):
                self.assertIn(macos_signing.identity_kind(identity), build_app.DISTRIBUTIONS)

    def test_signing_failure_is_atomic_and_removes_staging_directory(self) -> None:
        destination = Path(self.temporary.name) / "atomic-signing" / "Studio.app"
        failure = macos_signing.SigningError("codesign failed for libfoo.dylib: rejected")
        with patch.object(macos_signing, "verify_signatures", side_effect=failure):
            with self.assertRaisesRegex(build_app.BuildError, "codesign failed for libfoo.dylib"):
                self.build(destination)
        self.assertFalse(destination.exists())
        self.assertEqual([], list(destination.parent.glob(".Studio.app.build-*")))

    def test_cli_defaults_to_ad_hoc_release_id_and_rejects_developer_id_with_placeholder_id(self) -> None:
        args = build_app.parse_args([])
        self.assertEqual(
            (macos_signing.RELEASE_BUNDLE_ID, "-", None, False),
            (args.bundle_id, args.sign_identity, args.entitlements_dir, args.no_hardened_runtime),
        )
        self.assertIsNone(build_app.parse_args(["--sign-identity", "none"]).sign_identity)
        released = build_app.parse_args(["--sign-identity", DEVELOPER_ID, "--bundle-id", "com.example.studio"])
        self.assertEqual(DEVELOPER_ID, released.sign_identity)
        default_id = build_app.parse_args(["--sign-identity", DEVELOPER_ID])
        self.assertEqual((macos_signing.RELEASE_BUNDLE_ID, DEVELOPER_ID), (default_id.bundle_id, default_id.sign_identity))
        with patch("sys.stderr"):
            with self.assertRaises(SystemExit) as raised:
                build_app.parse_args(["--sign-identity", DEVELOPER_ID, "--bundle-id", macos_signing.PLACEHOLDER_BUNDLE_ID])
        self.assertEqual(2, raised.exception.code)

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

    def test_runtime_staging_failure_is_atomic_and_removes_staging_directory(self) -> None:
        destination = Path(self.temporary.name) / "atomic-runtime" / "Studio.app"

        def fail_after_partial_stage(staging_runtime, *args, **kwargs):
            (staging_runtime / "python").mkdir(parents=True)
            (staging_runtime / "python" / "partial").write_text("half-synced")
            raise build_app.BuildError("simulated uv sync failure")

        with patch.object(build_app, "stage_runtime", side_effect=fail_after_partial_stage):
            with self.assertRaisesRegex(build_app.BuildError, "simulated uv sync failure"):
                self.build(destination)
        self.assertFalse(destination.exists())
        self.assertEqual([], list(destination.parent.glob(".Studio.app.build-*")))

    def test_platform_and_architecture_contract_fails_closed(self) -> None:
        with self.assertRaisesRegex(build_app.BuildError, "macOS only"):
            self.preflight(system="linux")
        with self.assertRaisesRegex(build_app.BuildError, "arm64 only"):
            self.preflight(architecture="x86_64")

        self.webframe.write_bytes(b"not a Mach-O executable")
        self.webframe.chmod(0o755)
        with self.assertRaisesRegex(build_app.BuildError, "Webframe is not a thin arm64 Mach-O"):
            self.preflight()

    def test_preflight_rejects_venv_conda_and_non_standalone_interpreters(self) -> None:
        venv = Path(self.temporary.name) / "venv"
        shutil.copytree(self.python_build, venv)
        (venv / "pyvenv.cfg").write_text("home = /opt/python/bin\n")
        with self.assertRaisesRegex(build_app.BuildError, "virtualenv cannot be bundled"):
            self.preflight(python_build=venv)

        conda = Path(self.temporary.name) / "miniconda3"
        shutil.copytree(self.python_build, conda)
        with self.assertRaisesRegex(build_app.BuildError, "conda interpreter cannot be bundled"):
            self.preflight(python_build=conda)
        conda_env = Path(self.temporary.name) / "plain-env"
        shutil.copytree(self.python_build, conda_env)
        (conda_env / "conda-meta").mkdir()
        with self.assertRaisesRegex(build_app.BuildError, "conda interpreter cannot be bundled"):
            self.preflight(python_build=conda_env)
        nested = Path(self.temporary.name) / "anaconda3" / "envs" / "studio"
        shutil.copytree(self.python_build, nested)
        with self.assertRaisesRegex(build_app.BuildError, "conda interpreter cannot be bundled"):
            self.preflight(python_build=nested)
        # A component merely containing "conda" is not a conda install.
        secondary = Path(self.temporary.name) / "secondary-builds" / build_app.PYTHON_BUILD_NAME
        shutil.copytree(self.python_build, secondary)
        self.assertEqual(secondary, self.preflight(python_build=secondary)["python_build"])

        linked = Path(self.temporary.name) / "linked-python"
        shutil.copytree(self.python_build, linked)
        (linked / "bin" / "python3.11").unlink()
        (linked / "bin" / "python3.11").symlink_to(self.python_build / "bin" / "python3.11")
        with self.assertRaisesRegex(build_app.BuildError, "requires a real file"):
            self.preflight(python_build=linked)

        (self.python_build / "bin" / "python3.11").write_bytes(X86_64_MACHO + b"python")
        with self.assertRaisesRegex(build_app.BuildError, "python is not a thin arm64"):
            self.preflight()

    def test_preflight_rejects_non_arm64_uv_and_wrong_python_version(self) -> None:
        self.uv.write_bytes(X86_64_MACHO + b"uv-binary")
        with self.assertRaisesRegex(build_app.BuildError, "uv is not a thin arm64 Mach-O"):
            self.preflight()
        self.uv.write_bytes(ARM64_MACHO + b"uv-binary")
        with patch.object(build_app, "command_output", side_effect=lambda argv, env=None: (
            "uv 0.9.18 (test)" if argv[-1] == "--version" else "3.11.9"
        )):
            with self.assertRaisesRegex(build_app.BuildError, "3.11.11 is required"):
                self.preflight()
        inputs = self.preflight()
        self.assertEqual("uv 0.9.18 (test)", inputs["uv_version"])
        self.assertEqual(self.python_build, inputs["python_build"])

    def test_preflight_rejects_output_paths_unsafe_for_scripts(self) -> None:
        for character in ("'", '"', "\\", "$", "\n"):
            with self.subTest(character=repr(character)):
                destination = Path(self.temporary.name) / f"bad{character}name" / "Studio.app"
                with self.assertRaisesRegex(build_app.BuildError, "--output path must not contain"):
                    self.build(destination)
                self.assertFalse(destination.parent.exists())

    def test_whole_bundle_scan_exempts_only_lock_comment_home_paths(self) -> None:
        home = build_app.home_directories()[0]
        lock = self.root / build_app.LOCK_NAME
        original = lock.read_text()
        lock.write_text(f"#    uv pip compile --python {home}/signal/.venv/bin/python\n" + original)
        destination = Path(self.temporary.name) / "exempt.app"
        self.build(destination)
        manifest = json.loads(
            (destination / "Contents" / "Resources" / "studio" / "source-manifest.json").read_text()
        )
        self.assertEqual(
            {"Contents/Resources/studio/requirements-runtime.lock.txt"},
            set(manifest["host_path_exemptions"]),
        )

        lock.write_text(original + f"--find-links {home}/wheels\n")
        with self.assertRaisesRegex(build_app.BuildError, "embeds a build, checkout or home path: .*lock"):
            self.build(Path(self.temporary.name) / "lock-leak.app")
        lock.write_text(original)
        (self.root / "app.js").write_text(f"const cache = {json.dumps(str(self.root))};\n")
        with self.assertRaisesRegex(build_app.BuildError, "embeds a build, checkout or home path: .*app.js"):
            self.build(Path(self.temporary.name) / "source-leak.app")
        self.assertEqual([], list(Path(self.temporary.name).glob(".*.app.build-*")))

    def test_http_server_version_matches_release_version(self) -> None:
        import server

        self.assertEqual(
            f"SeeknalStudio/{build_app.VERSION}", server.Handler.server_version
        )


class RuntimeStagingHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_copy_python_tree_dereferences_internal_links_and_drops_bytecode(self) -> None:
        source = self.root / "cpython"
        (source / "bin").mkdir(parents=True)
        (source / "lib" / "python3.11" / "__pycache__").mkdir(parents=True)
        (source / "bin" / "python3.11").write_bytes(ARM64_MACHO)
        (source / "bin" / "python3.11").chmod(0o755)
        (source / "bin" / "python3").symlink_to("python3.11")
        (source / "lib" / "python3.11" / "os.py").write_text("# os\n")
        (source / "lib" / "python3.11" / "__pycache__" / "os.cpython-311.pyc").write_bytes(b"stale")
        (source / "lib" / "current").symlink_to("python3.11", target_is_directory=True)
        target = self.root / "staged"
        build_app.copy_python_tree(source, target)

        self.assertFalse((target / "bin" / "python3").is_symlink())
        self.assertEqual(ARM64_MACHO, (target / "bin" / "python3").read_bytes())
        self.assertTrue(os.access(target / "bin" / "python3", os.X_OK))
        self.assertFalse((target / "lib" / "current").exists())
        self.assertFalse((target / "lib" / "python3.11" / "__pycache__").exists())
        self.assertEqual([], [path for path in target.rglob("*") if path.is_symlink()])

    def test_copy_python_tree_rejects_links_outside_the_build(self) -> None:
        outside = self.root / "outside"
        outside.write_text("secret")
        for kind in ("file", "directory"):
            source = self.root / f"cpython-{kind}"
            (source / "bin").mkdir(parents=True)
            if kind == "file":
                (source / "bin" / "python3").symlink_to(outside)
            else:
                (source / "lib").symlink_to(self.root, target_is_directory=True)
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(build_app.BuildError, "points outside the build"):
                    build_app.copy_python_tree(source, self.root / f"staged-{kind}")

    def test_shebang_rewrite_touches_only_scripts_naming_the_staged_python(self) -> None:
        bin_dir = self.root / "Seeknal Studio.app" / "python" / "bin"
        bin_dir.mkdir(parents=True)
        python = bin_dir / "python3.11"
        python.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" "PYTHONPATH=${PYTHONPATH-unset}" '
            '"PYTHONUNBUFFERED=${PYTHONUNBUFFERED-unset}"\n'
        )
        python.chmod(0o755)
        body = "import sys\nfrom pkg import main\nsys.exit(main())\n"
        (bin_dir / "direct").write_text(f"#!{python}\n{body}")
        (bin_dir / "wrapped").write_text(
            f"#!/bin/sh\n'''exec' '{python}' \"$0\" \"$@\"\n' '''\n{body}"
        )
        # The temporary directory sits under the /var symlink; uv may record
        # either spelling of the staging interpreter.
        real_python = os.path.realpath(python)
        self.assertNotEqual(str(python), real_python)
        (bin_dir / "resolved").write_text(f"#!{real_python}\n{body}")
        upstream = "#!/bin/sh\n'''exec' \"$(dirname -- \"$(realpath -- \"$0\")\")/python3.11\" \"$0\" \"$@\"\n' '''\n" + body
        (bin_dir / "pydoc3.11").write_text(upstream)
        (bin_dir / "other").write_text("#!/usr/bin/env python3\n" + body)
        for script in bin_dir.iterdir():
            script.chmod(0o755)

        rewritten = build_app.rewrite_console_scripts(bin_dir, python)
        self.assertEqual(["direct", "resolved", "wrapped"], rewritten)
        for name in rewritten:
            content = (bin_dir / name).read_text()
            self.assertEqual(build_app.SCRIPT_TRAMPOLINE + body, content)
            self.assertNotIn(str(python), content)
            self.assertNotIn(real_python, content)
        self.assertEqual(upstream, (bin_dir / "pydoc3.11").read_text())
        self.assertEqual("#!/usr/bin/env python3\n" + body, (bin_dir / "other").read_text())

        # The trampoline runs the interpreter beside the script from any cwd,
        # drops code-selecting variables and keeps PYTHONUNBUFFERED.
        completed = subprocess.run(
            [str(bin_dir / "direct"), "argument one"],
            cwd=self.root,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": "/elsewhere", "PYTHONUNBUFFERED": "1"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            ["-s", "-B", str(bin_dir / "direct"), "argument one",
             "PYTHONPATH=unset", "PYTHONUNBUFFERED=1"],
            completed.stdout.splitlines(),
        )

    def test_shim_and_trampoline_keep_the_environment_but_unset_code_selectors(self) -> None:
        unset = "unset PYTHONHOME PYTHONPATH PYTHONSTARTUP PYTHONUSERBASE"
        for label, text in (("shim", build_app.SEEKNAL_SHIM), ("trampoline", build_app.SCRIPT_TRAMPOLINE)):
            with self.subTest(script=label):
                self.assertNotIn(" -E ", text)
                self.assertIn(" -s -B ", text)
                self.assertIn("/bin/realpath", text)
                self.assertIn(unset if label == "shim" else unset.replace("unset", "unset'"), text)
        self.assertIn(" -s -B -P -c ", build_app.SEEKNAL_SHIM)
        self.assertEqual(1, build_app.SEEKNAL_SHIM.count("|| exit 1"))

        runtime = self.root / "runtime"
        python = runtime / "python" / "bin" / "python3.11"
        python.parent.mkdir(parents=True)
        python.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" "PYTHONPATH=${PYTHONPATH-unset}" '
            '"PYTHONUNBUFFERED=${PYTHONUNBUFFERED-unset}"\n'
        )
        shim = runtime / "tools" / "seeknal"
        shim.parent.mkdir()
        shim.write_text(build_app.SEEKNAL_SHIM)
        for script in (python, shim):
            script.chmod(0o755)
        linked = self.root / "elsewhere" / "seeknal"
        linked.parent.mkdir()
        linked.symlink_to(shim)
        for entry in (shim, linked):
            with self.subTest(entry=entry.name):
                completed = subprocess.run(
                    [str(entry), "run", "--full"],
                    cwd=self.root,
                    env={"PATH": "/usr/bin:/bin", "PYTHONPATH": "/elsewhere", "PYTHONUNBUFFERED": "1"},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                lines = completed.stdout.splitlines()
                self.assertEqual(["-s", "-B", "-P", "-c"], lines[:4])
                self.assertIn("from seeknal.cli.main import main", lines[4])
                self.assertEqual(["run", "--full", "PYTHONPATH=unset", "PYTHONUNBUFFERED=1"], lines[5:])

    def test_launcher_shim_and_trampoline_drop_prefix_moving_variables(self) -> None:
        # PYTHONEXECUTABLE and __PYVENV_LAUNCHER__ move sys.prefix even under
        # -E/-I; PYTHONPLATLIBDIR moves the stdlib without -E (shim, trampoline
        # and the service launch.py starts). The launcher also drops runtime
        # selection, and PATH lacks dirname so only absolute tools work.
        contents = self.root / "Seeknal Studio.app" / "Contents"
        bin_dir = contents / "Resources" / "runtime" / "python" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "python3.11").write_text("#!/bin/sh\n/usr/bin/env\n")
        launcher = contents / "MacOS" / "Seeknal Studio"
        launcher.parent.mkdir()
        shutil.copyfile(require_launcher(self), launcher)
        shim = contents / "Resources" / "runtime" / "tools" / "seeknal"
        shim.parent.mkdir()
        shim.write_text(build_app.SEEKNAL_SHIM)
        trampoline = bin_dir / "console"
        trampoline.write_text(build_app.SCRIPT_TRAMPOLINE + "print('unreachable')\n")
        for script in (bin_dir / "python3.11", launcher, shim, trampoline):
            script.chmod(0o755)
        hostile = {
            "PYTHONEXECUTABLE": "/elsewhere/bin/python3.11",
            "__PYVENV_LAUNCHER__": "/elsewhere/bin/python3.11",
            "PYTHONPLATLIBDIR": "/elsewhere/lib",
            "PYTHONWARNINGS": "error::elsewhere.Warning",
            "PYTHONPYCACHEPREFIX": "/elsewhere/pycache",
            "VIRTUAL_ENV": "/elsewhere/venv",
            # Native-code selectors: by name in every script, DYLD_* by prefix
            # in the launcher (macOS purges them for /bin/sh in the scripts).
            "LD_LIBRARY_PATH": "/elsewhere/lib",
            "OPENSSL_CONF": "/elsewhere/openssl.cnf",
            "OPENSSL_MODULES": "/elsewhere/ossl-modules",
            "OPENSSL_ENGINES": "/elsewhere/engines",
            "SSLKEYLOGFILE": "/elsewhere/keys.log",
            "DYLD_LIBRARY_PATH": "/elsewhere/lib",
            "DYLD_FALLBACK_LIBRARY_PATH": "/elsewhere/lib",
        }
        selection = {
            "SEEKNAL_RUNTIME_PYTHON": "/usr/bin/python3",
            "SEEKNAL_SIGNAL": "/elsewhere/signal",
            "SEEKNAL_STUDIO_RUNTIME_CONFIG": "/elsewhere/runtime-config.json",
            "SEEKNAL_WEBFRAME": "/elsewhere/bin/webframe",
        }
        for script in (launcher, shim, trampoline):
            with self.subTest(script=script.name):
                completed = subprocess.run(
                    [str(script)],
                    cwd=self.root,
                    env={"PATH": str(self.root / "no-tools"), "PYTHONUNBUFFERED": "1",
                         **hostile, **selection},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                child = dict(line.split("=", 1) for line in completed.stdout.splitlines() if "=" in line)
                self.assertEqual([], sorted(set(hostile) & set(child)))
                self.assertEqual("1", child["PYTHONUNBUFFERED"])
                if script == launcher:
                    self.assertEqual([], sorted(set(selection) & set(child)))
        for text in (build_app.SEEKNAL_SHIM, build_app.SCRIPT_TRAMPOLINE):
            self.assertNotIn("dirname", text)

    def test_launcher_shim_and_trampoline_ignore_exported_functions_and_shell_options(self) -> None:
        # macOS /bin/sh is bash 3.2: it imports exported functions, which
        # shadow cd and pwd, and honours SHELLOPTS, whose xtrace expands PS4.
        contents = self.root / "Seeknal Studio.app" / "Contents"
        bin_dir = contents / "Resources" / "runtime" / "python" / "bin"
        foreign = self.root / "foreign"
        interpreters = {
            "in-bundle": bin_dir / "python3.11",
            "foreign-launcher": foreign / "Resources" / "runtime" / "python" / "bin" / "python3.11",
            "foreign-runtime": foreign / "python" / "bin" / "python3.11",
        }
        # The interpreters are -p scripts so only a shell in front of them (a
        # launcher or shim) could honour SHELLOPTS; the compiled launcher has none.
        for label, interpreter in interpreters.items():
            interpreter.parent.mkdir(parents=True, exist_ok=True)
            interpreter.write_text(f'#!/bin/sh -p\nprintf "%s\\n" {label} "$@"\n')
        launcher = contents / "MacOS" / "Seeknal Studio"
        launcher.parent.mkdir()
        shutil.copyfile(require_launcher(self), launcher)
        shim = contents / "Resources" / "runtime" / "tools" / "seeknal"
        shim.parent.mkdir()
        shim.write_text(build_app.SEEKNAL_SHIM)
        trampoline = bin_dir / "console"
        trampoline.write_text(build_app.SCRIPT_TRAMPOLINE + "print('unreachable')\n")
        for script in (*interpreters.values(), launcher, shim, trampoline):
            script.chmod(0o755)
        for script in (launcher, shim, trampoline):
            marker = self.root / f"traced-{script.name}"
            hijacks = {
                "cd": {"BASH_FUNC_cd%%": f'() {{ builtin cd -- "{foreign}"; }}'},
                "pwd": {"BASH_FUNC_pwd%%": f'() {{ printf "%s\\n" "{foreign}"; }}'},
                "xtrace": {"SHELLOPTS": "xtrace", "PS4": f'$(/usr/bin/touch "{marker}")'},
            }
            for name, hijack in hijacks.items():
                with self.subTest(script=script.name, hijack=name):
                    completed = subprocess.run(
                        [str(script)],
                        cwd=self.root,
                        env={"PATH": str(self.root / "no-tools"), **hijack},
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    self.assertEqual("in-bundle", completed.stdout.splitlines()[0])
                    self.assertFalse(marker.exists())

    def test_shebang_rewrite_fails_when_a_script_still_names_the_staged_python(self) -> None:
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        python = bin_dir / "python3.11"
        python.write_bytes(ARM64_MACHO)
        (bin_dir / "odd").write_text(f"#!/bin/sh\nexec {python} -m odd\n")
        with self.assertRaisesRegex(build_app.BuildError, "still name the staging python"):
            build_app.rewrite_console_scripts(bin_dir, python)

    def test_macho_minos_reads_thin_and_fat_binaries_and_ignores_other_files(self) -> None:
        thin = self.root / "thin.so"
        thin.write_bytes(macho_with_minos((15, 0, 0)))
        slice_bytes = macho_with_minos((26, 3, 0))
        fat = self.root / "fat.dylib"
        offset = 4096
        fat.write_bytes(
            struct.pack(">II", 0xCAFEBABE, 1)
            + struct.pack(">IIIII", 0x0100000C, 0, offset, len(slice_bytes), 12)
            + b"\0" * (offset - 28)
            + slice_bytes
        )
        java = self.root / "Example.class"
        java.write_bytes(struct.pack(">IHH", 0xCAFEBABE, 0, 65))
        (self.root / "script.py").write_text("print('hi')\n")
        ios = self.root / "ios.dylib"
        ios.write_bytes(macho_with_minos((30, 0, 0), platform_id=2))

        self.assertEqual([(15, 0, 0)], build_app.macho_minos(thin))
        self.assertEqual([(26, 3, 0)], build_app.macho_minos(fat))
        self.assertIsNone(build_app.macho_minos(java))
        self.assertIsNone(build_app.macho_minos(self.root / "script.py"))
        self.assertEqual([], build_app.macho_minos(ios))
        self.assertEqual(((26, 3, 0), 3), build_app.max_macho_minos(self.root))
        self.assertEqual("26.3", build_app.version_text((26, 3, 0)))

    def test_minimum_system_check_fails_above_ls_minimum_system_version(self) -> None:
        for version in ((11, 0, 0), (15, 0, 0)):
            build_app.check_minimum_system(version)
        for version in ((15, 0, 1), (15, 4, 0), (26, 2, 0)):
            with self.subTest(version=version):
                with self.assertRaisesRegex(build_app.BuildError, "above LSMinimumSystemVersion 15.0"):
                    build_app.check_minimum_system(version)

    def test_compiled_launcher_execs_bundled_python_with_exact_argv(self) -> None:
        compiled = require_launcher(self)
        contents = self.root / "Seeknal Studio.app" / "Contents"
        python = contents / "Resources" / "runtime" / "python" / "bin" / "python3.11"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        python.chmod(0o755)
        launcher = contents / "MacOS" / "Seeknal Studio"
        launcher.parent.mkdir()
        shutil.copyfile(compiled, launcher)
        launcher.chmod(0o755)
        linked = self.root / "elsewhere" / "Seeknal Studio"
        linked.parent.mkdir()
        linked.symlink_to(launcher)
        real_contents = Path(os.path.realpath(contents))
        for entry in (launcher, linked):
            with self.subTest(entry=str(entry.parent.name)):
                completed = subprocess.run(
                    [str(entry), "a", "b c", "d'e"],
                    cwd=self.root,
                    env={"PATH": str(self.root / "no-tools")},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(
                    ["-E", "-s", "-B", f"{real_contents}/Resources/studio/launch.py", "a", "b c", "d'e"],
                    completed.stdout.splitlines(),
                )
        python.unlink()
        completed = subprocess.run([str(launcher)], capture_output=True, text=True, env={})
        self.assertNotEqual(0, completed.returncode)
        self.assertEqual("", completed.stdout)
        self.assertIn("cannot start the bundled Python", completed.stderr)

    def test_written_runtime_config_is_relative_schema_two(self) -> None:
        config = self.root / "studio" / ".runtime" / "runtime-config.json"
        build_app.write_runtime_config(
            config, lock_sha256="a" * 64, distributions_sha256="b" * 64, distribution_count=152
        )
        payload = json.loads(config.read_text())
        self.assertEqual(
            {
                "schema_version": 2,
                "kind": "bundled",
                "runtime_root": "../../runtime",
                "python": "python/bin/python3.11",
                "uv": "tools/uv",
                "seeknal_shim": "tools/seeknal",
                "lock_sha256": "a" * 64,
                "distributions_sha256": "b" * 64,
                "distribution_count": 152,
                "expected_seeknal_version": "2.14.0",
            },
            payload,
        )

    def test_files_containing_finds_needles_across_chunk_boundaries(self) -> None:
        needle = "/Users/builder/checkout"
        split = self.root / "split.bin"
        split.write_bytes(b"x" * (1024 * 1024 - 5) + needle.encode() + b"y")
        (self.root / "clean.txt").write_text("nothing here")
        self.assertEqual(["split.bin"], build_app.files_containing(self.root, [needle]))


SITE = build_app.SITE_PACKAGES
# One staged path per RUNTIME_PRUNE rule, in rule order; the test fails if a
# rule is added without an example here.
PRUNE_EXAMPLES = (
    f"{SITE}/pandas/tests/frame/test_api.py",
    f"{SITE}/tornado/test/web_test.py",
    f"{SITE}/numpy/_core/_umath_tests.cpython-311-darwin.so",
    f"{SITE}/pyarrow/_pyarrow_cpp_tests.cpython-311-darwin.so",
    "python/lib/python3.11/lib-dynload/_testclinic.cpython-311-darwin.so",
    "python/lib/python3.11/tkinter/__init__.py",
    "python/lib/python3.11/idlelib/idle.py",
    "python/lib/python3.11/turtledemo/clock.py",
    "python/lib/python3.11/turtle.py",
    "python/lib/tcl8.6/init.tcl",
    "python/lib/tcl8/8.6/http-2.9.8.tm",
    "python/lib/tk8.6/tk.tcl",
    "python/lib/itcl4.2.2/itcl.tcl",
    "python/lib/thread2.8.7/ttrace.tcl",
    "python/bin/idle3",
    "python/bin/idle3.11",
    "python/lib/python3.11/lib2to3/main.py",
    "python/bin/2to3",
    "python/bin/2to3-3.11",
    "python/share/man/man1/python3.11.1",
)
# Near misses every rule must leave alone.
PRUNE_SURVIVORS = (
    f"{SITE}/jedi/third_party/django-stubs/django-stubs/test/client.pyi",
    f"{SITE}/numpy/testing/__init__.py",
    f"{SITE}/numpy/_core/_multiarray_umath.cpython-311-darwin.so",
    f"{SITE}/pydantic_ai/models/test.py",
    f"{SITE}/jinja2/tests.py",
    f"{SITE}/pandas/_testing/__init__.py",
    f"{SITE}/pandas-3.1.0.dist-info/METADATA",
    "python/lib/python3.11/lib-dynload/_crypt.cpython-311-darwin.so",
    "python/lib/python3.11/turtle_helpers.py",
    "python/lib/python3.11/unittest/__init__.py",
    "python/lib/libpython3.11.dylib",
    "python/bin/python3.11",
    "python/include/python3.11/Python.h",
)


class PruneRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = Path(os.path.realpath(temporary.name)) / "runtime"

    def write(self, relative: str, data: bytes = b"x") -> Path:
        path = self.runtime / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_every_rule_has_an_example_and_a_reason(self) -> None:
        self.assertEqual(len(build_app.RUNTIME_PRUNE), len(PRUNE_EXAMPLES))
        for (pattern, reason), example in zip(build_app.RUNTIME_PRUNE, PRUNE_EXAMPLES):
            with self.subTest(pattern=pattern):
                self.assertTrue(reason.strip())
                self.assertTrue(
                    example == pattern
                    or example.startswith(pattern + "/")
                    or Path(example).match(pattern)
                    or any(Path(parent).match(pattern) for parent in Path(example).parents),
                    f"{example} does not exercise {pattern}",
                )
                self.assertFalse(pattern.startswith("/") or ".." in Path(pattern).parts)
                self.assertNotIn(".dist-info", pattern)

    def test_prune_removes_reviewed_paths_keeps_near_misses_and_records_counts(self) -> None:
        macho = macho_with_minos((11, 0, 0))
        for relative in PRUNE_EXAMPLES:
            self.write(relative, macho if relative.endswith(".so") else b"pruned")
        nested = self.write(f"{SITE}/pandas/tests/io/tests/test_nested.py", b"nested")
        test_macho = self.write(f"{SITE}/greenlet/tests/_test_extension.cpython-311-darwin.so", macho)
        for relative in PRUNE_SURVIVORS:
            self.write(relative, b"kept")
        record_bytes = (
            b"pandas/_testing/__init__.py,sha256=a,4\r\n"
            b"pandas/tests/frame/test_api.py,sha256=b,6\r\n"
            b"pandas/tests/io/tests/test_nested.py,sha256=c,6\r\n"
            b"pandas-3.1.0.dist-info/RECORD,,\r\n"
        )
        record = self.write(f"{SITE}/pandas-3.1.0.dist-info/RECORD", record_bytes)
        untouched = self.write(f"{SITE}/jinja2-3.1.6.dist-info/RECORD", b"jinja2/tests.py,sha256=d,4\n")

        result = build_app.prune_runtime(self.runtime)

        for relative in PRUNE_EXAMPLES:
            self.assertFalse((self.runtime / relative).exists(), relative)
        self.assertFalse(nested.exists())
        self.assertFalse(test_macho.exists())
        for relative in PRUNE_SURVIVORS:
            self.assertEqual(b"kept", (self.runtime / relative).read_bytes(), relative)
        self.assertTrue((self.runtime / "python" / "bin").is_dir())
        # Rows of pruned files go; every other byte of RECORD stays.
        self.assertEqual(
            b"pandas/_testing/__init__.py,sha256=a,4\r\npandas-3.1.0.dist-info/RECORD,,\r\n",
            record.read_bytes(),
        )
        self.assertEqual(b"jinja2/tests.py,sha256=d,4\n", untouched.read_bytes())
        self.assertEqual(2, result["record_rows_dropped"])
        rules = result["rules"]
        self.assertEqual([pattern for pattern, _ in build_app.RUNTIME_PRUNE], [rule["pattern"] for rule in rules])
        self.assertTrue(all(rule["paths"] >= 1 and rule["reason"] for rule in rules))
        # pandas/tests (its nested tests/ goes with it, counted once) and greenlet/tests.
        self.assertEqual(2, rules[0]["paths"])
        self.assertEqual(3, rules[0]["files"])
        # tornado/test only: jedi's django.test stubs stay.
        self.assertEqual(1, rules[1]["paths"])
        self.assertEqual(len(PRUNE_EXAMPLES) + 2, result["files"])
        self.assertEqual(sum(rule["files"] for rule in rules), result["files"])
        self.assertEqual(sum(rule["bytes"] for rule in rules), result["bytes"])
        self.assertEqual(sum(rule["macho_files"] for rule in rules), result["macho_files"])
        # greenlet's test extension and the three named test extensions.
        self.assertEqual(4, result["macho_files"])

    def test_a_rule_that_matches_nothing_fails_the_build(self) -> None:
        self.write("python/bin/python3.11")
        with self.assertRaisesRegex(build_app.BuildError, "matched nothing.*review RUNTIME_PRUNE.*share/man"):
            build_app.prune_runtime(self.runtime, (("python/share/man", "manual pages"),))
        self.assertTrue((self.runtime / "python" / "bin" / "python3.11").is_file())

    def test_prune_never_touches_distribution_metadata_or_symlinks(self) -> None:
        self.write(f"{SITE}/pkg-1.0.dist-info/tests/METADATA")
        with self.assertRaisesRegex(build_app.BuildError, "distribution metadata"):
            build_app.prune_runtime(self.runtime, ((f"{SITE}/**/tests", "fixture"),))
        self.assertTrue((self.runtime / SITE / "pkg-1.0.dist-info" / "tests" / "METADATA").is_file())

        outside = self.runtime.parent / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("outside")
        (self.runtime / "python" / "share").mkdir(parents=True)
        (self.runtime / "python" / "share" / "man").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(build_app.BuildError, "symlink"):
            build_app.prune_runtime(self.runtime, (("python/share/man", "fixture"),))
        self.assertTrue((outside / "keep.txt").is_file())


class StageRuntimeOrchestrationTests(unittest.TestCase):
    """stage_runtime with uv, compileall and the interpreter replaced by fakes."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # Left lexical (/var/...) so stage_runtime's canonicalisation is exercised.
        self.root = Path(temporary.name)
        self.python_build = self.root / build_app.PYTHON_BUILD_NAME
        (self.python_build / "bin").mkdir(parents=True)
        (self.python_build / "bin" / "python3.11").write_bytes(ARM64_MACHO)
        (self.python_build / "bin" / "python3.11").chmod(0o755)
        (self.python_build / "lib" / "python3.11" / "site-packages").mkdir(parents=True)
        (self.python_build / "lib" / "libpython3.11.dylib").write_bytes(b"libpython")
        self.write_dist(self.python_build / "lib" / "python3.11" / "site-packages", "pip", "24.3.1")
        self.resources = self.root / "Studio.app" / "Contents" / "Resources"
        self.lock = self.resources / "studio" / build_app.LOCK_NAME
        self.lock.parent.mkdir(parents=True)
        self.lock.write_text("seeknal==2.14.0 \\\n    --hash=sha256:" + "0" * 64 + "\ntabulate==0.10.0\n")
        self.pins = build_app.locked_pins(self.lock)
        self.uv = self.root / "uv"
        self.uv.write_bytes(ARM64_MACHO + b"uv")
        self.uv.chmod(0o755)
        self.calls: list[list[str]] = []
        self.leak: str | None = None
        self.identity_changes: dict = {}
        for patcher in (
            patch.object(build_app, "run_build_step", side_effect=self.fake_step),
            patch.object(build_app, "relocate_python_build"),
            patch.object(build_app, "runtime_identity", side_effect=self.fake_identity),
            patch.object(runtime_resolver, "runtime_identity", side_effect=self.fake_identity),
            # The real list is exercised by PruneRuntimeTests and the release build.
            patch.object(build_app, "RUNTIME_PRUNE", ((f"{SITE}/tabulate/tests", "fixture test suite"),)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.pruned_before_compileall: bool | None = None

    @staticmethod
    def write_dist(site_packages: Path, name: str, version: str) -> None:
        info = site_packages / f"{name}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")

    def fake_step(self, argv, environment) -> None:
        self.calls.append(list(argv))
        if "compileall" in argv:
            tests = Path(argv[-1]) / "python3.11" / "site-packages" / "tabulate" / "tests"
            self.pruned_before_compileall = not tests.exists()
        if "--python" not in argv:
            return
        site = Path(argv[argv.index("--python") + 1]).parents[1] / "lib" / "python3.11" / "site-packages"
        if "sync" in argv:
            for pin in self.pins:
                self.write_dist(site, *pin.split("=="))
            (site / "tabulate" / "tests").mkdir(parents=True)
            (site / "tabulate" / "tests" / "test_output.py").write_text("def test(): pass\n")
            (site / "tabulate" / "__init__.py").write_text("")
            (site / "tabulate-0.10.0.dist-info" / "RECORD").write_text(
                "tabulate/__init__.py,sha256=e,0\ntabulate/tests/test_output.py,sha256=f,17\n"
            )
            self.write_dist(site, "setuptools", "75.6.0")
            if self.leak is not None:
                (site / "leaky.pth").write_text(self.leak + "\n")
        elif "uninstall" in argv:
            for name in argv[argv.index("--break-system-packages") + 1:]:
                for info in site.glob(f"{name}-*.dist-info"):
                    shutil.rmtree(info)

    def fake_identity(self, python) -> RuntimeIdentity:
        python = Path(python)
        prefix = Path(os.path.realpath(python.parents[1]))
        module = prefix / "lib" / "python3.11" / "site-packages" / "seeknal" / "__init__.py"
        values = {
            "python": python,
            "seeknal": prefix / "bin" / "seeknal",
            "sdk_root": module.parent,
            "module_file": module,
            "version": "2.14.0",
            "dist_version": "2.14.0",
            "prefix": prefix,
            "distributions_sha256": distributions_digest(self.pins),
            "distribution_count": len(self.pins),
        }
        values.update(self.identity_changes)
        return RuntimeIdentity(**values)

    def stage(self):
        return build_app.stage_runtime(self.resources / "runtime", self.python_build, self.uv, self.lock)

    def test_stage_runtime_syncs_wheels_only_uninstalls_extras_and_verifies(self) -> None:
        runtime, manifest = self.stage()
        sync = next(call for call in self.calls if "sync" in call)
        self.assertIn("--no-build", sync)
        self.assertIn("--require-hashes", sync)
        self.assertEqual(["--link-mode", "copy"], sync[sync.index("--link-mode"):sync.index("--link-mode") + 2])
        uninstall = next(call for call in self.calls if "uninstall" in call)
        self.assertEqual(["pip", "setuptools"], uninstall[uninstall.index("--break-system-packages") + 1:])
        compileall = next(call for call in self.calls if "compileall" in call)
        self.assertIn("unchecked-hash", compileall)
        # Isolated, so a compileall.py in the builder's cwd cannot run.
        self.assertEqual(["-I", "-B", "-m", "compileall"], compileall[1:5])
        self.assertEqual("bundled", runtime.kind)
        self.assertEqual(len(self.pins), manifest["distribution_count"])
        runtime_root = Path(os.path.realpath(self.resources / "runtime"))
        self.assertEqual({"python", "tools"}, {path.name for path in runtime_root.iterdir()})
        self.assertEqual({"uv", "seeknal"}, {path.name for path in (runtime_root / "tools").iterdir()})
        config = json.loads((self.lock.parent / ".runtime" / "runtime-config.json").read_text())
        self.assertEqual(runtime_resolver.BUNDLED_SCHEMA_VERSION, config["schema_version"])

    def test_stage_runtime_prunes_before_bytecode_and_records_it_without_touching_distributions(self) -> None:
        runtime, manifest = self.stage()
        site = Path(os.path.realpath(self.resources / "runtime")) / SITE
        self.assertTrue(self.pruned_before_compileall)
        self.assertFalse((site / "tabulate" / "tests").exists())
        self.assertTrue((site / "tabulate" / "__init__.py").is_file())
        self.assertEqual(
            "tabulate/__init__.py,sha256=e,0\n", (site / "tabulate-0.10.0.dist-info" / "RECORD").read_text()
        )
        self.assertEqual(
            {
                "rules": [{
                    "pattern": f"{SITE}/tabulate/tests", "reason": "fixture test suite",
                    "paths": 1, "files": 1, "bytes": 17, "macho_files": 0,
                }],
                "files": 1,
                "bytes": 17,
                "macho_files": 0,
                "record_rows_dropped": 1,
            },
            manifest["pruned"],
        )
        # The distributions, and so the resolver's digest and count, are unchanged.
        self.assertEqual(len(self.pins), manifest["distribution_count"])
        self.assertEqual(distributions_digest(self.pins), manifest["distributions_sha256"])
        self.assertEqual("bundled", runtime.kind)

    def test_distribution_count_or_digest_mismatch_fails_the_build(self) -> None:
        for changes in (
            {"distribution_count": len(self.pins) + 1},
            {"distributions_sha256": distributions_digest(["seeknal==2.14.0"])},
        ):
            with self.subTest(changes=sorted(changes)):
                shutil.rmtree(self.resources / "runtime", ignore_errors=True)
                self.identity_changes = changes
                with self.assertRaisesRegex(build_app.BuildError, "differ from the 2 locked pins"):
                    self.stage()

    def test_leaked_staging_or_home_path_fails_the_build(self) -> None:
        bundle = self.resources.parent.parent
        for leak in (
            str(self.resources / "runtime"),
            os.path.realpath(self.resources / "runtime"),
            # The whole-bundle scan skips runtime/, so any path under the
            # bundle root must be caught here, in both spellings.
            str(bundle / "Contents" / "Resources" / "studio" / build_app.LOCK_NAME),
            os.path.realpath(bundle),
            build_app.home_directories()[0],
        ):
            with self.subTest(leak=leak):
                shutil.rmtree(self.resources / "runtime", ignore_errors=True)
                self.leak = leak
                with self.assertRaisesRegex(build_app.BuildError, "embed a build or home path: .*leaky.pth"):
                    self.stage()


if __name__ == "__main__":
    unittest.main()
