from __future__ import annotations

import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import macos_signing
from macos_signing import SignTarget, SigningError


ROOT = Path(__file__).resolve().parents[1]
ENTITLEMENTS = ROOT / "packaging" / "macos" / "entitlements"
BUNDLE_ID = macos_signing.RELEASE_BUNDLE_ID
PLACEHOLDER_BUNDLE_ID = macos_signing.PLACEHOLDER_BUNDLE_ID
DEVELOPER_ID = "Developer ID Application: Example Corp (ABCDE12345)"
APPLE_DEVELOPMENT = "Apple Development: Jane Doe (FGHIJ67890)"
TOOL_PATH = {"PATH": "/usr/bin:/bin"}


def thin(filetype: int) -> bytes:
    return struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, filetype, 0, 0, 0, 0)


def fat(*filetypes: int) -> bytes:
    """A universal binary with one 4 KiB-aligned slice per file type."""
    offset = 4096
    header = struct.pack(">II", 0xCAFEBABE, len(filetypes)) + b"".join(
        struct.pack(">IIIII", 0x0100000C, 0, offset * (index + 1), 32, 12)
        for index in range(len(filetypes))
    )
    return header.ljust(offset, b"\0") + b"".join(thin(filetype).ljust(offset, b"\0") for filetype in filetypes)


def write(path: Path, data: bytes, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)
    return path


def make_info_plist(app: Path, executable: str = "Seeknal Studio", bundle_id: str = BUNDLE_ID) -> None:
    (app / "Contents").mkdir(parents=True, exist_ok=True)
    with (app / "Contents" / "Info.plist").open("wb") as output:
        plistlib.dump(
            {"CFBundleIdentifier": bundle_id, "CFBundleExecutable": executable, "CFBundlePackageType": "APPL"},
            output,
        )


class FakeCodesign:
    """Answers codesign like a correctly signed bundle unless told otherwise."""

    def __init__(self, app: Path) -> None:
        self.app = app
        self.calls: list[list[str]] = []
        self.flags = "0x10002(adhoc,runtime)"
        self.entitlements: dict[str, dict] = {}
        self.identifiers: dict[str, str] = {}

    def __call__(self, argv, *, timeout=600):
        argv = list(argv)
        self.calls.append(argv)
        path = argv[-1]
        if "--sign" in argv and Path(path) == self.app:
            seal = self.app / "Contents" / "_CodeSignature" / "CodeResources"
            seal.parent.mkdir(exist_ok=True)
            seal.write_bytes(b"<plist/>")
        stdout = stderr = ""
        if argv[1:3] == ["-d", "-vv"]:
            identifier = self.identifiers.get(path, Path(path).name)
            stderr = f"Executable={path}\nIdentifier={identifier}\nCodeDirectory v=20500 flags={self.flags} hashes=1\n"
        elif "--entitlements" in argv and argv[1] == "-d":
            value = self.entitlements.get(path)
            stdout = "" if value is None else plistlib.dumps(value).decode()
        return subprocess.CompletedProcess(argv, 0, stdout, stderr)


class IdentityTests(unittest.TestCase):
    def test_release_bundle_id_is_pinned(self) -> None:
        self.assertEqual("tech.mta.seeknal.studio", macos_signing.RELEASE_BUNDLE_ID)

    def test_identity_kind_is_read_from_the_certificate_name(self) -> None:
        cases = {
            None: "none",
            "-": "ad-hoc",
            DEVELOPER_ID: "developer-id",
            APPLE_DEVELOPMENT: "apple-development",
            "Mac Developer: Jane Doe (FGHIJ67890)": "apple-development",
            "Apple Distribution: Example Corp (ABCDE12345)": "apple-distribution",
            "0123456789ABCDEF0123456789ABCDEF01234567": "other",
            "Example Corp": "other",
        }
        for identity, kind in cases.items():
            with self.subTest(identity=identity):
                self.assertEqual(kind, macos_signing.identity_kind(identity))

    def test_only_developer_id_is_timestamped(self) -> None:
        target = SignTarget(Path("/tmp/x"), "library")
        for identity, timestamp in ((DEVELOPER_ID, "--timestamp"), (APPLE_DEVELOPMENT, "--timestamp=none"),
                                    ("Example Corp", "--timestamp=none"), ("-", "--timestamp=none")):
            with self.subTest(identity=identity):
                argv = macos_signing.codesign_command(target, identity, ENTITLEMENTS, bundle_id=BUNDLE_ID)
                self.assertIn(timestamp, argv)
                self.assertEqual(1, sum(arg.startswith("--timestamp") for arg in argv))

    def test_placeholder_markers_match_whole_components_for_every_real_identity(self) -> None:
        for bundle_id in ("dev.seeknal.studio.local", "dev.seeknal.studio-local", "com.example.Placeholder.app",
                          "com.unsigned.studio", PLACEHOLDER_BUNDLE_ID):
            for identity in (DEVELOPER_ID, APPLE_DEVELOPMENT, "Example Corp"):
                with self.subTest(bundle_id=bundle_id, identity=identity):
                    with self.assertRaisesRegex(SigningError, "refusing to sign with placeholder bundle id"):
                        macos_signing.check_release_identity(bundle_id, identity)
        for bundle_id in ("com.localytics.studio", "com.example.unsignedness", "io.placeholders.studio",
                          "com.example.studio"):
            with self.subTest(bundle_id=bundle_id):
                macos_signing.check_release_identity(bundle_id, DEVELOPER_ID)


class MachOTypeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_filetypes_of_thin_universal_object_and_non_macho_files(self) -> None:
        cases = {
            "exe": (thin(2), 2),
            "lib.dylib": (thin(6), 6),
            "ext.so": (thin(8), 8),
            "python.o": (thin(1), 1),
            "universal.so": (fat(8, 8), 8),
            "libtcl.a": (b"!<arch>\n" + b"\0" * 64, None),
            "Example.class": (struct.pack(">IHH", 0xCAFEBABE, 0, 65), None),
            "script": (b"#!/bin/sh\n", None),
            "empty": (b"", None),
        }
        for name, (data, expected) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(expected, macos_signing.macho_filetype(write(self.root / name, data)))
        with self.assertRaisesRegex(SigningError, "slices have different file types"):
            macos_signing.macho_filetype(write(self.root / "mixed", fat(6, 8)))


class FakeBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = Path(temporary.name) / "Seeknal Studio.app"
        make_info_plist(self.app)
        contents = self.app / "Contents"
        self.main = write(contents / "MacOS" / "Seeknal Studio", thin(2), 0o755)
        runtime = contents / "Resources" / "runtime"
        python_bin = runtime / "python" / "bin"
        self.pythons = [write(python_bin / name, thin(2), 0o755) for name in ("python", "python3", "python3.11")]
        write(python_bin / "seeknal", b"#!/bin/sh -p\n", 0o755)
        self.libpython = write(runtime / "python" / "lib" / "libpython3.11.dylib", thin(6))
        self.extension = write(runtime / "python" / "lib" / "python3.11" / "lib-dynload" / "_ssl.so", thin(8))
        self.universal = write(runtime / "python" / "lib" / "python3.11" / "site-packages" / "lxml.so", fat(8, 8))
        write(runtime / "python" / "lib" / "python3.11" / "config-3.11-darwin" / "python.o", thin(1))
        write(runtime / "python" / "lib" / "libtcl8.6.a", b"!<arch>\n" + b"\0" * 64)
        self.uv = write(runtime / "tools" / "uv", thin(2), 0o755)
        write(runtime / "tools" / "seeknal", b"#!/bin/sh -p\n", 0o755)
        self.webframe = write(contents / "Resources" / "studio" / "bin" / "webframe", thin(2), 0o755)
        self.other = write(runtime / "python" / "lib" / "python3.11" / "site-packages" / "pkg" / "helper", thin(2), 0o755)
        write(contents / "Resources" / "studio" / "launch.py", b"print('hi')\n")
        self.codesign = FakeCodesign(self.app)
        patcher = patch.object(macos_signing, "run_tool", side_effect=self.codesign)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_signable_files_orders_libraries_helpers_then_bundle_and_skips_objects(self) -> None:
        targets = macos_signing.signable_files(self.app)
        roles = {target.path: target.role for target in targets}
        self.assertEqual(SignTarget(self.app, "main"), targets[-1])
        self.assertEqual(
            {self.libpython, self.extension, self.universal},
            {target.path for target in targets if target.role == "library"},
        )
        self.assertEqual({"python"}, {roles[path] for path in self.pythons})
        self.assertEqual("uv", roles[self.uv])
        self.assertEqual("webframe", roles[self.webframe])
        self.assertEqual("executable", roles[self.other])
        self.assertNotIn(self.main, roles)  # signed through the bundle
        self.assertFalse(any(path.suffix in (".o", ".a") for path in roles))
        library_positions = [index for index, target in enumerate(targets) if target.role == "library"]
        helper_positions = [index for index, target in enumerate(targets) if target.role not in ("library", "main")]
        self.assertLess(max(library_positions), min(helper_positions))
        self.assertEqual(10, len(targets))

    def test_main_executable_must_be_a_macho_executable(self) -> None:
        self.main.write_bytes(b"#!/bin/sh -p\nexec python\n")
        with self.assertRaisesRegex(SigningError, "main executable is not a Mach-O executable"):
            macos_signing.signable_files(self.app)

    def test_sign_bundle_signs_inside_out_with_role_options_and_never_deep(self) -> None:
        macos_signing.sign_bundle(self.app, "-", ENTITLEMENTS, bundle_id=BUNDLE_ID, jobs=2)
        signed = [call for call in self.codesign.calls if "--sign" in call]
        self.assertEqual(10, len(signed))
        for call in signed:
            with self.subTest(target=call[-1]):
                self.assertNotIn("--deep", call)
                self.assertEqual(["--force", "--sign", "-"], call[1:4])
                self.assertEqual(["--options", "runtime"], call[4:6])
                self.assertIn("--timestamp=none", call)
                self.assertNotIn("--timestamp", call)
        by_path = {Path(call[-1]): call for call in signed}
        python = by_path[self.pythons[2]]
        self.assertEqual(f"{BUNDLE_ID}.python", python[python.index("--identifier") + 1])
        self.assertEqual(str(ENTITLEMENTS / "python.plist"), python[python.index("--entitlements") + 1])
        for path, role in ((self.uv, "uv"), (self.webframe, "webframe")):
            call = by_path[path]
            self.assertEqual(f"{BUNDLE_ID}.{role}", call[call.index("--identifier") + 1])
            self.assertEqual(str(ENTITLEMENTS / f"{role}.plist"), call[call.index("--entitlements") + 1])
        for path in (self.libpython, self.extension, self.universal, self.other):
            self.assertNotIn("--identifier", by_path[path])
            self.assertNotIn("--entitlements", by_path[path])
        bundle = signed[-1]
        self.assertEqual(str(self.app), bundle[-1])
        self.assertEqual(str(ENTITLEMENTS / "launcher.plist"), bundle[bundle.index("--entitlements") + 1])
        self.assertNotIn("--identifier", bundle)  # CFBundleIdentifier names the bundle
        order = [Path(call[-1]) for call in signed]
        self.assertLess(
            max(order.index(path) for path in (self.libpython, self.extension, self.universal)),
            min(order.index(path) for path in (*self.pythons, self.uv, self.webframe, self.other)),
        )

    def test_unsealed_signing_leaves_the_bundle_for_seal_bundle(self) -> None:
        macos_signing.sign_bundle(self.app, "-", ENTITLEMENTS, bundle_id=BUNDLE_ID, seal=False)
        self.assertNotIn(str(self.app), [call[-1] for call in self.codesign.calls])
        self.assertFalse((self.app / "Contents" / "_CodeSignature").exists())
        macos_signing.seal_bundle(self.app, "-", ENTITLEMENTS, bundle_id=BUNDLE_ID, hardened_runtime=False)
        self.assertEqual(str(self.app), self.codesign.calls[-1][-1])
        self.assertNotIn("runtime", self.codesign.calls[-1])
        self.assertTrue((self.app / "Contents" / "_CodeSignature" / "CodeResources").is_file())

    def test_developer_id_is_timestamped_and_refused_with_the_placeholder_id(self) -> None:
        for bundle_id in (PLACEHOLDER_BUNDLE_ID, "dev.seeknal.studio.local", "com.example.Placeholder.app"):
            with self.subTest(bundle_id=bundle_id):
                for call in (macos_signing.sign_bundle, macos_signing.seal_bundle):
                    with self.assertRaisesRegex(SigningError, "refusing to sign with placeholder bundle id"):
                        call(self.app, DEVELOPER_ID, ENTITLEMENTS, bundle_id=bundle_id)
        self.assertEqual([], self.codesign.calls)
        macos_signing.sign_bundle(self.app, DEVELOPER_ID, ENTITLEMENTS, bundle_id="com.example.studio")
        signed = {Path(call[-1]): call for call in self.codesign.calls if "--sign" in call}
        self.assertTrue(all("--timestamp" in call and DEVELOPER_ID in call for call in signed.values()))
        python = signed[self.pythons[2]]
        self.assertEqual("com.example.studio.python", python[python.index("--identifier") + 1])

    def test_entitlement_policy_is_enforced_before_signing(self) -> None:
        custom = Path(self.app.parent) / "entitlements"
        shutil.copytree(ENTITLEMENTS, custom)
        with (custom / "uv.plist").open("wb") as output:
            plistlib.dump({"com.apple.security.get-task-allow": True}, output)
        with self.assertRaisesRegex(SigningError, "uv.plist must not grant com.apple.security.get-task-allow"):
            macos_signing.sign_bundle(self.app, "-", custom, bundle_id=BUNDLE_ID)
        shutil.copyfile(ENTITLEMENTS / "uv.plist", custom / "uv.plist")
        with (custom / "python.plist").open("wb") as output:
            plistlib.dump({}, output)
        with self.assertRaisesRegex(SigningError, "python.plist must grant .*disable-library-validation"):
            macos_signing.sign_bundle(self.app, "-", custom, bundle_id=BUNDLE_ID)
        with (custom / "python.plist").open("wb") as output:
            plistlib.dump({macos_signing.PYTHON_ENTITLEMENT: True}, output)
        with self.assertRaisesRegex(SigningError, "python.plist must grant com.apple.security.cs.allow-jit"):
            macos_signing.sign_bundle(self.app, "-", custom, bundle_id=BUNDLE_ID)
        shutil.copyfile(ENTITLEMENTS / "python.plist", custom / "python.plist")
        # JIT and foreign libraries are the interpreter's alone.
        for entitlement in macos_signing.PYTHON_ENTITLEMENTS:
            with self.subTest(entitlement=entitlement):
                with (custom / "webframe.plist").open("wb") as output:
                    plistlib.dump({entitlement: True}, output)
                with self.assertRaisesRegex(SigningError, f"webframe.plist must not grant {entitlement}"):
                    macos_signing.load_entitlements(custom)
        shutil.copyfile(ENTITLEMENTS / "webframe.plist", custom / "webframe.plist")
        (custom / "webframe.plist").unlink()
        with self.assertRaisesRegex(SigningError, "entitlements file is missing"):
            macos_signing.load_entitlements(custom)
        self.assertEqual([], self.codesign.calls)

    def test_failed_codesign_or_missing_seal_raises(self) -> None:
        def reject(argv, *, timeout=600):
            return subprocess.CompletedProcess(argv, 1, "", f"{argv[-1]}: invalid format\n")

        with patch.object(macos_signing, "run_tool", side_effect=reject):
            with self.assertRaisesRegex(SigningError, "codesign failed for .*invalid format"):
                macos_signing.sign_bundle(self.app, "-", ENTITLEMENTS, bundle_id=BUNDLE_ID)
        with patch.object(
            macos_signing, "run_tool", side_effect=lambda argv, timeout=600: subprocess.CompletedProcess(argv, 0, "", "")
        ):
            with self.assertRaisesRegex(SigningError, "wrote no resource seal"):
                macos_signing.seal_bundle(self.app, "-", ENTITLEMENTS, bundle_id=BUNDLE_ID)

    def verify(self, **options):
        return macos_signing.verify_signatures(self.app, ENTITLEMENTS, bundle_id=BUNDLE_ID, **options)

    def correct_signatures(self) -> None:
        expected = macos_signing.load_entitlements(ENTITLEMENTS)
        for path in self.pythons:
            self.codesign.entitlements[str(path)] = expected["python"]
            self.codesign.identifiers[str(path)] = f"{BUNDLE_ID}.python"
        for path, role in ((self.uv, "uv"), (self.webframe, "webframe")):
            self.codesign.identifiers[str(path)] = f"{BUNDLE_ID}.{role}"
        self.codesign.identifiers[str(self.main)] = BUNDLE_ID

    def test_verify_checks_strict_deep_runtime_flags_entitlements_and_identifiers(self) -> None:
        self.correct_signatures()
        result = self.verify()
        self.assertEqual(
            [macos_signing.CODESIGN, "--verify", "--strict", "--deep", "-vv", str(self.app)],
            self.codesign.calls[0],
        )
        self.assertEqual(10, result["signed_files"])
        self.assertIn("Contents/MacOS/Seeknal Studio", result["helpers"])
        self.assertEqual(
            {macos_signing.PYTHON_ENTITLEMENT: True, macos_signing.JIT_ENTITLEMENT: True},
            result["helpers"]["Contents/Resources/runtime/python/bin/python3.11"]["entitlements"],
        )
        self.assertEqual((0, []), (result["dlopen_checked"], result["load_order_retried"]))

        self.codesign.flags = "0x2(adhoc)"
        with self.assertRaisesRegex(SigningError, "not signed with the hardened runtime"):
            self.verify()
        self.verify(hardened_runtime=False)
        self.codesign.flags = "0x10002(adhoc,runtime)"
        self.codesign.entitlements[str(self.pythons[0])] = {}
        with self.assertRaisesRegex(SigningError, "python/bin/python has entitlements {}"):
            self.verify()
        self.correct_signatures()
        self.codesign.identifiers[str(self.webframe)] = "a.out"
        with self.assertRaisesRegex(SigningError, "webframe has identifier a.out"):
            self.verify()

    def test_verify_fails_when_a_signed_library_cannot_be_loaded(self) -> None:
        self.correct_signatures()
        failed = {"failures": [[str(self.extension), "code signature invalid"]], "load_order_retried": []}
        with patch.object(macos_signing, "dlopen_sweep", return_value=failed) as sweep:
            with self.assertRaisesRegex(SigningError, "1 signed libraries failed to load: _ssl.so: code signature"):
                self.verify(python=self.pythons[2])
        self.assertEqual(
            {str(self.libpython), str(self.extension), str(self.universal)}, set(sweep.call_args.args[1])
        )

    def test_verify_and_the_build_check_record_load_order_retries_relative_to_the_app(self) -> None:
        self.correct_signatures()
        retried = {"failures": [], "load_order_retried": [str(self.universal)]}
        with patch.object(macos_signing, "dlopen_sweep", return_value=retried):
            result = self.verify(python=self.pythons[2])
            loaded = macos_signing.check_libraries_load(self.app, self.pythons[2])
        relative = "Contents/Resources/runtime/python/lib/python3.11/site-packages/lxml.so"
        self.assertEqual((3, [relative]), (result["dlopen_checked"], result["load_order_retried"]))
        self.assertEqual({"dlopen_checked": 3, "load_order_retried": [relative]}, loaded)


class DlopenSweepTests(unittest.TestCase):
    """dlopen_sweep's retry rule with the per-process passes stubbed."""

    EMUTLS = "dlopen(libgfortran.5.dylib, 0x0006): symbol not found in flat namespace '___emutls_get_address'"

    def sweep(self, passes: dict[tuple[str, ...], list[list[str]]]) -> tuple[dict, list[list[str]]]:
        calls: list[list[str]] = []

        def fake(_python, libraries, _timeout):
            calls.append(list(libraries))
            return passes[tuple(libraries)]

        with patch.object(macos_signing, "_dlopen_pass", side_effect=fake):
            return macos_signing.dlopen_sweep(Path("/python"), ["a", "b", "c"], 60), calls

    def test_only_the_load_order_symbol_is_retried_alone_and_recorded(self) -> None:
        result, calls = self.sweep({
            ("a", "b", "c"): [["a", self.EMUTLS], ["b", "code signature invalid"]],
            ("a",): [],
        })
        self.assertEqual({"failures": [["b", "code signature invalid"]], "load_order_retried": ["a"]}, result)
        self.assertEqual([["a", "b", "c"], ["a"]], calls)  # b is never given a second chance

    def test_a_load_order_failure_that_also_fails_alone_still_counts(self) -> None:
        result, _ = self.sweep({("a", "b", "c"): [["c", self.EMUTLS]], ("c",): [["c", self.EMUTLS]]})
        self.assertEqual({"failures": [["c", self.EMUTLS]], "load_order_retried": []}, result)

    def test_a_python_that_prints_nothing_is_a_signing_error(self) -> None:
        for stdout in ("", "not json\n"):
            with self.subTest(stdout=stdout):
                done = subprocess.CompletedProcess([], 0, stdout, "boom")
                with patch.object(macos_signing.subprocess, "run", return_value=done):
                    with self.assertRaisesRegex(SigningError, "printed no dlopen result: boom"):
                        macos_signing._dlopen_pass(Path("/python"), ["a"], 60)


# mmap(MAP_JIT), write "mov w0, #42; ret" with JIT write protection off, run it.
JIT_PROGRAM = r"""
#include <errno.h>
#include <libkern/OSCacheControl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
int main(void)
{
    void *page = mmap(NULL, 16384, PROT_READ | PROT_WRITE | PROT_EXEC, MAP_PRIVATE | MAP_ANON | MAP_JIT, -1, 0);
    if (page == MAP_FAILED) {
        printf("mmap failed %d\n", errno);
        return 3;
    }
    const uint32_t code[] = {0x52800540, 0xD65F03C0};
    pthread_jit_write_protect_np(0);
    memcpy(page, code, sizeof code);
    pthread_jit_write_protect_np(1);
    sys_icache_invalidate(page, sizeof code);
    printf("jit %d\n", ((int (*)(void))page)());
    return 0;
}
"""


def clang(*arguments: str) -> None:
    sdk = subprocess.run(
        ["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-path"],
        capture_output=True, text=True, check=True, env=TOOL_PATH,
    ).stdout.strip()
    subprocess.run(
        ["/usr/bin/xcrun", "--sdk", "macosx", "clang", "-arch", "arm64",
         "-mmacosx-version-min=15.0", "-isysroot", sdk, *arguments],
        capture_output=True, text=True, check=True, env=TOOL_PATH,
    )


class AdHocSigningTests(unittest.TestCase):
    """Real codesign on a tiny bundle: a compiled launcher, helper and dylib."""

    @classmethod
    def setUpClass(cls) -> None:
        if subprocess.run(
            ["/usr/bin/xcrun", "--sdk", "macosx", "--find", "clang"], capture_output=True, env=TOOL_PATH
        ).returncode != 0:
            raise unittest.SkipTest("the Command Line Tools clang is unavailable")
        cls.temporary = tempfile.TemporaryDirectory()
        build = Path(cls.temporary.name) / "build"
        build.mkdir()
        (build / "main.c").write_text("int main(void) { return 0; }\n")
        (build / "demo.c").write_text("int seeknal_demo(void) { return 42; }\n")
        cls.executable = build / "main"
        cls.dylib = build / "libdemo.dylib"
        clang("-o", str(cls.executable), str(build / "main.c"))
        clang("-dynamiclib", "-install_name", "@rpath/libdemo.dylib", "-o", str(cls.dylib), str(build / "demo.c"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temporary.cleanup()

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = Path(temporary.name) / "Seeknal Studio.app"
        make_info_plist(self.app)
        contents = self.app / "Contents"
        write(contents / "MacOS" / "Seeknal Studio", self.executable.read_bytes(), 0o755)
        write(contents / "Resources" / "runtime" / "tools" / "uv", self.executable.read_bytes(), 0o755)
        self.library = write(
            contents / "Resources" / "runtime" / "python" / "lib" / "libdemo.dylib", self.dylib.read_bytes()
        )
        write(contents / "Resources" / "runtime" / "python" / "lib" / "python.o", thin(1))
        self.resource = write(contents / "Resources" / "studio" / "launch.py", b"print('hi')\n")

    def test_ad_hoc_hardened_bundle_verifies_strictly_and_detects_tampering(self) -> None:
        macos_signing.sign_bundle(self.app, "-", ENTITLEMENTS, bundle_id=BUNDLE_ID)
        self.assertTrue((self.app / "Contents" / "_CodeSignature" / "CodeResources").is_file())
        result = macos_signing.verify_signatures(self.app, ENTITLEMENTS, bundle_id=BUNDLE_ID)
        self.assertEqual(3, result["signed_files"])
        main = result["helpers"]["Contents/MacOS/Seeknal Studio"]
        self.assertEqual(BUNDLE_ID, main["identifier"])
        self.assertIn("runtime", main["flags"])
        self.assertIn("adhoc", main["flags"])
        uv = result["helpers"]["Contents/Resources/runtime/tools/uv"]
        self.assertEqual(f"{BUNDLE_ID}.uv", uv["identifier"])
        details = subprocess.run(
            ["/usr/bin/codesign", "-d", "-vv", str(self.library)], capture_output=True, text=True, env=TOOL_PATH
        )
        self.assertEqual(0, details.returncode, details.stderr)
        self.assertIn("runtime", details.stderr)
        # The signed library still loads, and the sweep reports nothing.
        self.assertEqual(
            {"failures": [], "load_order_retried": []},
            macos_signing.dlopen_sweep(Path(sys.executable), [str(self.library)], 60),
        )

        self.resource.write_text("print('tampered')\n")
        with self.assertRaisesRegex(SigningError, "codesign --verify failed"):
            macos_signing.verify_signatures(self.app, ENTITLEMENTS, bundle_id=BUNDLE_ID)

    def test_ad_hoc_signs_and_verifies_with_any_valid_bundle_id(self) -> None:
        for bundle_id in (PLACEHOLDER_BUNDLE_ID, "com.example.studio"):
            with self.subTest(bundle_id=bundle_id):
                make_info_plist(self.app, bundle_id=bundle_id)
                macos_signing.sign_bundle(self.app, "-", ENTITLEMENTS, bundle_id=bundle_id)
                result = macos_signing.verify_signatures(self.app, ENTITLEMENTS, bundle_id=bundle_id)
                helpers = result["helpers"]
                self.assertEqual(bundle_id, helpers["Contents/MacOS/Seeknal Studio"]["identifier"])
                self.assertIn("adhoc", helpers["Contents/MacOS/Seeknal Studio"]["flags"])
                self.assertEqual(f"{bundle_id}.uv", helpers["Contents/Resources/runtime/tools/uv"]["identifier"])

    def test_dlopen_sweep_ignores_failures_caused_only_by_load_order(self) -> None:
        # libgcc_s opened RTLD_LOCAL first hides ___emutls_get_address from libgfortran.
        dylibs = ROOT / ".runtime" / "venv" / "lib" / "python3.11" / "site-packages" / "scipy" / ".dylibs"
        order = [str(dylibs / "libgcc_s.1.1.dylib"), str(dylibs / "libgfortran.5.dylib")]
        if not all(Path(path).is_file() for path in order):
            self.skipTest("the checkout runtime has no scipy libgfortran")
        self.assertEqual(
            [order[1]], [path for path, _ in macos_signing._dlopen_pass(Path(sys.executable), order, 60)]
        )
        first = macos_signing._dlopen_pass(Path(sys.executable), order, 60)
        self.assertIn(macos_signing.LOAD_ORDER_SYMBOL, first[0][1])
        self.assertEqual(
            {"failures": [], "load_order_retried": [order[1]]},
            macos_signing.dlopen_sweep(Path(sys.executable), order, 60),
        )

    def test_dlopen_sweep_reports_libraries_that_cannot_load(self) -> None:
        broken = write(self.app.parent / "broken.dylib", thin(6))
        result = macos_signing.dlopen_sweep(Path(sys.executable), [str(self.library), str(broken)], 60)
        self.assertEqual([str(broken)], [path for path, _ in result["failures"]])
        self.assertEqual([], result["load_order_retried"])

    def test_hardened_map_jit_needs_allow_jit_which_only_python_gets(self) -> None:
        # The same program signed for the python role and for a plain helper:
        # under the hardened runtime only allow-jit lets mmap(MAP_JIT) succeed.
        source = self.app.parent / "jit.c"
        source.write_text(JIT_PROGRAM)
        program = self.app.parent / "jit"
        clang("-o", str(program), str(source))
        outcomes = {}
        for role in ("python", "executable"):
            copy = self.app.parent / role / "jit"
            copy.parent.mkdir()
            shutil.copyfile(program, copy)
            copy.chmod(0o755)
            macos_signing._sign(macos_signing.codesign_command(
                SignTarget(copy, role), "-", ENTITLEMENTS, bundle_id=BUNDLE_ID
            ))
            ran = subprocess.run([str(copy)], capture_output=True, text=True, env=TOOL_PATH, timeout=30)
            outcomes[role] = (ran.returncode, ran.stdout.strip())
        self.assertEqual((0, "jit 42"), outcomes["python"])
        self.assertEqual((3, "mmap failed 22"), outcomes["executable"])  # EINVAL


if __name__ == "__main__":
    unittest.main()
