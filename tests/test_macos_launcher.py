from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest

import build_app


ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging" / "macos"
ENTITLEMENTS = PACKAGING / "entitlements"
HOSTILE = {
    **{name: "/hostile" for name in build_app.UNSET_PYTHON_ENV.split()},
    **{name: "/hostile" for name in build_app.UNSET_NATIVE_ENV.split()},
    **{name: "/hostile" for name in build_app.UNSET_RUNTIME_SELECTION.split()},
}
# Variables that select native code: dyld's (by prefix) and OpenSSL's.
NATIVE_HIJACK = {
    "DYLD_INSERT_LIBRARIES": "/hostile/libinject.dylib",
    "DYLD_LIBRARY_PATH": "/hostile/lib",
    "DYLD_FRAMEWORK_PATH": "/hostile/Frameworks",
    "DYLD_PRINT_LIBRARIES": "1",
    "LD_LIBRARY_PATH": "/hostile/lib",
    "OPENSSL_CONF": "/hostile/openssl.cnf",
    "OPENSSL_MODULES": "/hostile/ossl-modules",
    "OPENSSL_ENGINES": "/hostile/engines",
    "SSLKEYLOGFILE": "/hostile/keys.log",
}
# Prints argv, a marker and the environment, NUL-separated; exits FAKE_EXIT.
MARK = "--environment--"
FAKE_PYTHON = f"""#!/bin/sh
MARK={MARK}
printf '%s\\0' "$0" "$@" "$MARK"
/usr/bin/env -0
exit "${{FAKE_EXIT:-0}}"
"""
# The same dump from a compiled program, so the environ block is seen raw:
# no shell in between to merge duplicates or drop entries without '='.
RAW_PYTHON = f"""#include <stdio.h>
extern char **environ;
int main(int argc, char *argv[])
{{
    for (int i = 0; i < argc; i++)
        printf("%s%c", argv[i], 0);
    printf("%s%c", "{MARK}", 0);
    for (char **entry = environ; *entry != NULL; entry++)
        printf("%s%c", *entry, 0);
    return 0;
}}
"""
SHELL_HIJACK = {
    "SHELLOPTS": "xtrace",
    "BASHOPTS": "extdebug",
    "PS4": "$(echo hijacked)",
    "BASH_ENV": "/hostile/bash_env",
    "ENV": "/hostile/env",
    "CDPATH": "/hostile",
    "GLOBIGNORE": "*",
    "BASH_FUNC_cd%%": "() { echo hijacked; }",
    "BASH_FUNC_pwd%%": "() { echo hijacked; }",
}
# Runs execve with an exact environ block (duplicates, entries without '=').
RAW_EXECVE = """import ctypes, sys
libc = ctypes.CDLL(None, use_errno=True)
path = sys.argv[1].encode()
argv = (ctypes.c_char_p * 2)(path, None)
entries = [entry.encode() for entry in sys.argv[2:]]
envp = (ctypes.c_char_p * (len(entries) + 1))(*entries, None)
libc.execve(path, argv, envp)
raise SystemExit(f"execve failed: {ctypes.get_errno()}")
"""


def load(name: str, path: Path):
    # By path: the top-level name "packaging" belongs to the PyPI distribution.
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_launcher = load("seeknal_build_launcher", PACKAGING / "launcher" / "build_launcher.py")
make_icon = load("seeknal_make_placeholder_icon", PACKAGING / "icon" / "make_placeholder_icon.py")


@unittest.skipUnless(build_launcher.clang_available(), "Apple clang (xcrun) is unavailable")
class CompiledLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.scratch = Path(cls.temporary.name).resolve()
        cls.binary = cls.compile("first")
        source = cls.scratch / "raw_python.c"
        source.write_text(RAW_PYTHON)
        cls.raw_python = cls.scratch / "raw_python"
        subprocess.run(
            [build_launcher.XCRUN, "--sdk", "macosx", "clang", "-o", str(cls.raw_python), str(source)],
            check=True, capture_output=True, env={"PATH": build_launcher.TOOL_PATH},
        )

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    @classmethod
    def compile(cls, label: str) -> Path:
        output = cls.scratch / label / "Seeknal Studio"
        output.parent.mkdir()
        cls.facts = build_launcher.compile_launcher(
            output,
            build_app.UNSET_PYTHON_ENV,
            build_app.UNSET_NATIVE_ENV,
            build_app.UNSET_RUNTIME_SELECTION,
            workdir=cls.scratch / label / "gen",
            prefixes=build_app.UNSET_NATIVE_PREFIXES,
        )
        return output

    def bundle(self, parent: Path, name: str = "Seeknal Studio.app") -> Path:
        contents = parent / name / "Contents"
        (contents / "MacOS").mkdir(parents=True)
        shutil.copy2(self.binary, contents / "MacOS" / "Seeknal Studio")
        python = contents / "Resources" / "runtime" / "python" / "bin" / "python3.11"
        python.parent.mkdir(parents=True)
        python.write_text(FAKE_PYTHON)
        python.chmod(0o755)
        (contents / "Resources" / "studio").mkdir()
        (contents / "Resources" / "studio" / "launch.py").write_text("")
        return contents

    def run_launcher(self, argv, environment=None, cwd=None):
        base = {"PATH": "/usr/bin:/bin", "HOME": str(self.scratch)}
        return subprocess.run(
            argv,
            env={**base, **(environment or {})},
            cwd=cwd,
            capture_output=True,
            timeout=30,
        )

    def parse(self, completed) -> tuple[list[str], dict[str, str]]:
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        items = [item.decode() for item in completed.stdout.split(b"\0")]
        marker = items.index(MARK)
        env = dict(item.partition("=")[::2] for item in items[marker + 1:] if item)
        return items[:marker], env

    def test_header_lists_the_builder_constants_in_order(self):
        names = (
            build_app.UNSET_PYTHON_ENV.split()
            + build_app.UNSET_NATIVE_ENV.split()
            + build_app.UNSET_RUNTIME_SELECTION.split()
            + list(build_launcher.SHELL_UNSET_NAMES)
        )
        header = build_launcher.render_env_header(
            build_app.UNSET_PYTHON_ENV, build_app.UNSET_NATIVE_ENV, build_app.UNSET_RUNTIME_SELECTION,
            prefixes=build_app.UNSET_NATIVE_PREFIXES,
        )
        listed, _, prefixed = header.partition("UNSET_PREFIXES")
        entries = lambda text: [line.strip().strip('",') for line in text.splitlines() if line.startswith("    ")]
        self.assertEqual(entries(listed), names)
        self.assertEqual(entries(prefixed), ["DYLD_", "BASH_FUNC_"])
        self.assertEqual(
            set(build_launcher.SHELL_UNSET_NAMES),
            {"SHELLOPTS", "BASHOPTS", "PS4", "BASH_ENV", "ENV", "CDPATH", "GLOBIGNORE"},
        )
        self.assertEqual(
            hashlib.sha256(header.encode()).hexdigest(), self.facts["env_header_sha256"]
        )

    def test_header_rejects_names_that_are_not_identifiers(self):
        for bad in ("A B=1", "A;B", '"A', "1A", ""):
            with self.subTest(bad=bad), self.assertRaises(build_launcher.LauncherBuildError):
                build_launcher.render_env_header([bad])
        with self.assertRaises(build_launcher.LauncherBuildError):
            build_launcher.render_env_header("")
        with self.assertRaises(build_launcher.LauncherBuildError):
            build_launcher.render_env_header("A", prefixes=["DYLD_*"])

    def test_compiles_to_identical_bytes_in_another_directory(self):
        second = self.compile("second")
        self.assertEqual(second.read_bytes(), self.binary.read_bytes())
        for needle in (str(self.scratch), str(ROOT), str(Path.home())):
            self.assertNotIn(needle.encode(), self.binary.read_bytes())

    def test_binary_is_thin_arm64_executable_for_macos_15(self):
        facts = build_launcher.macho_build(self.binary)
        self.assertEqual(facts["cputype"], build_launcher.CPU_TYPE_ARM64)
        self.assertEqual(facts["filetype"], build_launcher.MH_EXECUTE)
        self.assertEqual(facts["minos"], "15.0")
        self.assertEqual(self.facts["minos"], "15.0")
        self.assertEqual(self.facts["sha256"], hashlib.sha256(self.binary.read_bytes()).hexdigest())
        if Path("/usr/bin/vtool").exists():
            shown = subprocess.run(
                ["/usr/bin/vtool", "-show-build", str(self.binary)],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertRegex(shown, r"platform MACOS\s+minos 15\.0\b")
        lipo = subprocess.run(
            ["/usr/bin/lipo", "-archs", str(self.binary)], capture_output=True, text=True, check=True
        )
        self.assertEqual(lipo.stdout.split(), ["arm64"])

    def test_execs_bundled_python_with_exact_argv(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory) / "with spaces 'and' quotes")
            argv, _ = self.parse(
                self.run_launcher([str(contents / "MacOS" / "Seeknal Studio"), "a", "b c", "d'e", ""])
            )
        self.assertEqual(
            argv,
            [
                str(contents / "Resources" / "runtime" / "python" / "bin" / "python3.11"),
                "-E", "-s", "-B",
                str(contents / "Resources" / "studio" / "launch.py"),
                "a", "b c", "d'e", "",
            ],
        )

    def test_removes_hostile_variables_and_sets_bytecode_flags(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory))
            hostile = {
                **HOSTILE,
                "PYTHONDONTWRITEBYTECODE": "",
                "PYTHONNOUSERSITE": "0",
                "PYTHONUNBUFFERED": "1",
                "SEEKNAL_STUDIO_PROJECT": "/kept",
            }
            _, env = self.parse(
                self.run_launcher([str(contents / "MacOS" / "Seeknal Studio")], hostile)
            )
        for name in HOSTILE:
            self.assertNotIn(name, env)
        for name in ("PYTHONHOME", "PYTHONPATH", "__PYVENV_LAUNCHER__", "PYTHONEXECUTABLE", "SEEKNAL_WEBFRAME"):
            self.assertIn(name, HOSTILE)
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(env["PYTHONNOUSERSITE"], "1")
        self.assertEqual(env["PYTHONUNBUFFERED"], "1")
        self.assertEqual(env["SEEKNAL_STUDIO_PROJECT"], "/kept")
        self.assertEqual(env["PATH"], "/usr/bin:/bin")

    def test_removes_native_code_selectors_before_python(self):
        # dyld prunes DYLD_* from a hardened process's own environment, so the
        # signed app's launcher passes none on; the prefix filter is what stops
        # them when the launcher is not hardened (--sign-identity none). An
        # unhardened launcher would itself load DYLD_INSERT_LIBRARIES, so that
        # run sets only the variables dyld merely reads.
        harmless_dyld = {name: value for name, value in NATIVE_HIJACK.items() if name != "DYLD_INSERT_LIBRARIES"}
        for hardened, hijack in ((True, NATIVE_HIJACK), (False, harmless_dyld)):
            with self.subTest(hardened=hardened), tempfile.TemporaryDirectory(dir=self.scratch) as directory:
                contents = self.bundle(Path(directory))
                # The raw dump: a shell interpreter would hide DYLD_* (SIP purges them).
                shutil.copy2(self.raw_python, contents / "Resources" / "runtime" / "python" / "bin" / "python3.11")
                if hardened:
                    subprocess.run(
                        ["/usr/bin/codesign", "--force", "--sign", "-", "--options", "runtime",
                         str(contents / "MacOS" / "Seeknal Studio")],
                        check=True, capture_output=True, env={"PATH": build_launcher.TOOL_PATH},
                    )
                _, env = self.parse(
                    self.run_launcher(
                        [str(contents / "MacOS" / "Seeknal Studio")],
                        {**hijack, "DYLDX": "kept", "LD_PRELOAD_NOT_LISTED": "kept"},
                    )
                )
                self.assertEqual([], sorted(set(hijack) & set(env)))
                self.assertFalse([name for name in env if name.startswith("DYLD_")])
                self.assertEqual(("kept", "kept"), (env["DYLDX"], env["LD_PRELOAD_NOT_LISTED"]))

    def test_removes_shell_hijack_variables_and_keeps_ordinary_ones(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory))
            shutil.copy2(self.raw_python, contents / "Resources" / "runtime" / "python" / "bin" / "python3.11")
            ordinary = {"LANG": "en_US.UTF-8", "FOO": "bar baz"}
            _, env = self.parse(
                self.run_launcher(
                    [str(contents / "MacOS" / "Seeknal Studio")], {**SHELL_HIJACK, **ordinary}
                )
            )
        for name in SHELL_HIJACK:
            self.assertNotIn(name, env)
        self.assertFalse([name for name in env if name.startswith("BASH_FUNC_")])
        self.assertEqual(env["LANG"], "en_US.UTF-8")
        self.assertEqual(env["FOO"], "bar baz")
        self.assertEqual(env["HOME"], str(self.scratch))
        self.assertEqual(env["PATH"], "/usr/bin:/bin")

    def test_filters_a_raw_environment_with_duplicates_and_bare_entries(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory))
            shutil.copy2(self.raw_python, contents / "Resources" / "runtime" / "python" / "bin" / "python3.11")
            block = [
                "PYTHONPATH=/first",
                "FOO=1",
                "PYTHONPATH=/second",
                "BASH_FUNC_cd%%=() { echo one; }",
                "BASH_FUNC_cd%%=() { echo two; }",
                "BASH_FUNC_pwd%%=() { echo three; }",
                "SHELLOPTS",
                "SHELLOPTS=xtrace",
                "PS4=$(echo hijacked)",
                "PYTHONNOUSERSITE=0",
                "PYTHONDONTWRITEBYTECODE=",
                "PATH=/usr/bin:/bin",
                "SEEKNAL_WEBFRAME=/hostile",
                "SEEKNAL_WEBFRAME=/hostile2",
            ]
            completed = subprocess.run(
                [sys.executable, "-I", "-c", RAW_EXECVE, str(contents / "MacOS" / "Seeknal Studio"), *block],
                capture_output=True, timeout=30,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        items = [item.decode() for item in completed.stdout.split(b"\0")]
        environment = [item for item in items[items.index(MARK) + 1:] if item]
        self.assertEqual(
            environment,
            ["FOO=1", "PATH=/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE=1", "PYTHONNOUSERSITE=1"],
        )

    def test_a_plain_sh_child_does_not_run_inherited_shell_code(self):
        script = (
            "#!/bin/sh\n"
            'cd "$WORK"\n'
            'pwd > "$WORK/ran"\n'
        )
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            work = Path(directory)
            contents = self.bundle(work)
            python = contents / "Resources" / "runtime" / "python" / "bin" / "python3.11"
            python.write_text(script)
            hijack = {
                "WORK": str(work),
                "SHELLOPTS": "xtrace",
                "PS4": f'$(touch "{work}/MARKER")',
                "BASH_FUNC_cd%%": f'() {{ touch "{work}/FUNCTION"; }}',
                "BASH_FUNC_pwd%%": f'() {{ touch "{work}/FUNCTION"; }}',
            }
            # Control: the same script started without the launcher is hijacked.
            control = self.run_launcher([str(python)], hijack)
            self.assertEqual(control.returncode, 0, control.stderr.decode())
            self.assertTrue((work / "MARKER").exists())
            self.assertTrue((work / "FUNCTION").exists())
            for path in (work / "MARKER", work / "FUNCTION", work / "ran"):
                path.unlink(missing_ok=True)
            completed = self.run_launcher([str(contents / "MacOS" / "Seeknal Studio")], hijack)
            self.assertEqual(completed.returncode, 0, completed.stderr.decode())
            self.assertEqual((work / "ran").read_text().strip(), str(work))
            self.assertFalse((work / "MARKER").exists())
            self.assertFalse((work / "FUNCTION").exists())
            self.assertNotIn(b"+", completed.stderr)

    def test_resolves_the_real_bundle_through_a_symlink(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory) / "real place")
            link = Path(directory) / "elsewhere" / "Seeknal Studio"
            link.parent.mkdir()
            link.symlink_to(contents / "MacOS" / "Seeknal Studio")
            argv, _ = self.parse(self.run_launcher([str(link), "x"]))
        self.assertEqual(argv[0], str(contents / "Resources" / "runtime" / "python" / "bin" / "python3.11"))
        self.assertEqual(argv[4:], [str(contents / "Resources" / "studio" / "launch.py"), "x"])

    def test_resolves_relative_invocations(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory) / "rel dir")
            python = str(contents / "Resources" / "runtime" / "python" / "bin" / "python3.11")
            for cwd, command in (
                (contents / "MacOS", "./Seeknal Studio"),
                (contents.parent.parent, "Seeknal Studio.app/Contents/MacOS/Seeknal Studio"),
                (contents / "Resources", "../MacOS/Seeknal Studio"),
            ):
                with self.subTest(command=command):
                    argv, _ = self.parse(self.run_launcher([command], cwd=cwd))
                    self.assertEqual(argv[0], python)

    def test_drops_process_serial_number_arguments(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory))
            argv, _ = self.parse(
                self.run_launcher(
                    [str(contents / "MacOS" / "Seeknal Studio"), "-psn_0_1234567", "--project", "p", "-psn"]
                )
            )
        self.assertEqual(argv[5:], ["--project", "p", "-psn"])

    def test_child_exit_status_is_the_launcher_exit_status(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory))
            completed = self.run_launcher(
                [str(contents / "MacOS" / "Seeknal Studio")], {"FAKE_EXIT": "7"}
            )
        self.assertEqual(completed.returncode, 7)

    def test_fails_closed_when_the_runtime_is_missing(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory))
            shutil.rmtree(contents / "Resources" / "runtime")
            completed = self.run_launcher([str(contents / "MacOS" / "Seeknal Studio"), "a"])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"cannot start the bundled Python", completed.stderr)

    def test_fails_closed_when_the_runtime_is_not_executable(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            contents = self.bundle(Path(directory))
            (contents / "Resources" / "runtime" / "python" / "bin" / "python3.11").chmod(0o644)
            completed = self.run_launcher([str(contents / "MacOS" / "Seeknal Studio")])
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"Permission denied", completed.stderr)

    def test_fails_closed_when_the_python_path_would_be_truncated(self):
        # Contents fits PATH_MAX (1024) with MacOS/Seeknal Studio, but not with
        # Resources/runtime/python/bin/python3.11 appended.
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            base = Path(directory)
            needed = 995 - len(str(base / "Seeknal Studio.app" / "Contents"))
            self.assertGreater(needed, 10)
            parts = []
            while needed > 0:
                parts.append("d" * max(1, min(200, needed - 1)))
                needed -= len(parts[-1]) + 1
            # Only the launcher: the runtime's own path cannot even be created.
            contents = base.joinpath(*parts) / "Seeknal Studio.app" / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            shutil.copy2(self.binary, contents / "MacOS" / "Seeknal Studio")
            self.assertLess(len(str(contents / "MacOS" / "Seeknal Studio")), 1024)
            self.assertGreaterEqual(len(str(contents)) + len("/Resources/runtime/python/bin/python3.11"), 1024)
            completed = self.run_launcher(["./Seeknal Studio"], cwd=contents / "MacOS")
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"bundle path is too long", completed.stderr)


class EntitlementTests(unittest.TestCase):
    def test_plists_lint_and_grant_library_validation_and_jit_only_to_python(self):
        expected = {
            "launcher": {},
            "uv": {},
            "webframe": {},
            "python": {
                "com.apple.security.cs.allow-jit": True,
                "com.apple.security.cs.disable-library-validation": True,
            },
        }
        self.assertEqual(sorted(path.stem for path in ENTITLEMENTS.glob("*.plist")), sorted(expected))
        for name, entitlements in expected.items():
            path = ENTITLEMENTS / f"{name}.plist"
            with self.subTest(name=name):
                self.assertEqual(plistlib.loads(path.read_bytes()), entitlements)
                if Path("/usr/bin/plutil").exists():
                    subprocess.run(["/usr/bin/plutil", "-lint", str(path)], check=True, capture_output=True)


class PlaceholderIconTests(unittest.TestCase):
    def test_png_rendering_is_deterministic_and_well_formed(self):
        for size in (16, 32, 64):
            with self.subTest(size=size):
                first = make_icon.render_png(size)
                self.assertEqual(first, make_icon.render_png(size))
                self.assertTrue(first.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(int.from_bytes(first[16:20], "big"), size)
                self.assertEqual(int.from_bytes(first[20:24], "big"), size)

    @unittest.skipUnless(Path(make_icon.ICONUTIL).exists(), "iconutil is unavailable")
    def test_committed_icns_round_trips_with_every_size(self):
        committed = PACKAGING / "AppIcon.icns"
        self.assertTrue(committed.read_bytes().startswith(b"icns"))
        with tempfile.TemporaryDirectory() as directory:
            iconset = Path(directory) / "round.iconset"
            subprocess.run(
                [make_icon.ICONUTIL, "-c", "iconset", "-o", str(iconset), str(committed)],
                check=True, capture_output=True,
            )
            self.assertEqual(sorted(path.name for path in iconset.iterdir()), sorted(make_icon.ICONSET))
            if Path("/usr/bin/sips").exists():
                width = subprocess.run(
                    ["/usr/bin/sips", "-g", "pixelWidth", str(iconset / "icon_512x512@2x.png")],
                    check=True, capture_output=True, text=True,
                ).stdout
                self.assertRegex(width, r"pixelWidth: 1024\b")


if __name__ == "__main__":
    unittest.main()
