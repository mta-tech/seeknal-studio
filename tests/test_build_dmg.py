from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import build_app
import build_dmg
from build_dmg import DmgError


HEAD = "0123456789abcdef0123456789abcdef01234567"
NAME = "Seeknal-Studio-1.0.0-arm64-unsigned-0123456789ab.dmg"
DIRTY_NAME = "Seeknal-Studio-1.0.0-arm64-unsigned-0123456789ab-dirty.dmg"


def source_manifest(head: str | None = HEAD, dirty: bool = False) -> dict:
    """What build_app.py records: this checkout's source hashes and its git state."""
    return {
        "schema_version": 2,
        "git": None if head is None else {"head": head, "dirty": dirty},
        "sources": {name: build_app.sha256(build_app.ROOT / name) for name in build_app.SOURCE_FILES},
    }


def write_manifest(app: Path, manifest: dict) -> None:
    path = app / "Contents" / "Resources" / "studio" / "source-manifest.json"
    path.write_text(json.dumps(manifest) + "\n")


def make_app(root: Path, name: str = "Seeknal Studio.app", **git) -> Path:
    app = root / name
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources" / "studio").mkdir(parents=True)
    with (app / "Contents" / "Info.plist").open("wb") as output:
        plistlib.dump(
            {
                "CFBundleName": "Seeknal Studio",
                "CFBundleIdentifier": "dev.seeknal.studio.unsigned",
                "CFBundleShortVersionString": "1.0.0",
            },
            output,
        )
    launcher = app / "Contents" / "MacOS" / "Seeknal Studio"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    write_manifest(app, source_manifest(**git))
    return app


def completed(argv: list[str], stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class FakeRunner:
    """Answers each tool the builder calls; hdiutil and ditto act on plain directories."""

    def __init__(self, *, dirty: bool = False, fail: str | None = None, detach_failures: int = 0,
                 on_convert: object = None, volume_extras: tuple[str, ...] = ()) -> None:
        self.dirty = dirty
        self.fail = fail
        self.detach_failures = detach_failures
        self.on_convert = on_convert
        self.volume_extras = volume_extras
        # Calls are recorded by tool name; the executables as given go to argv0.
        self.calls: list[list[str]] = []
        self.argv0: list[str] = []
        self.image_format = "ULFO"

    def verbs(self) -> list[str]:
        return [" ".join(call[:2]) if call[0] in {"hdiutil", "git"} else call[0] for call in self.calls]

    def __call__(self, argv: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        self.argv0.append(argv[0])
        tool = Path(argv[0]).name
        argv = [tool, *argv[1:]]
        self.calls.append(argv)
        verb = argv[1] if len(argv) > 1 else ""
        if self.fail in (tool, f"{tool} {verb}"):
            raise DmgError(f"{tool} {verb} failed (fake)")
        if tool == "git":
            if "rev-parse" in argv:
                return completed(argv, HEAD + "\n")
            return completed(argv, " M README.md\n" if self.dirty else "")
        if tool == "codesign":
            return completed(argv, returncode=1, stderr=f"{argv[-1]}: code object is not signed at all\n")
        if tool == "du":
            return completed(argv, f"1000\t{argv[-1]}\n")
        if tool == "sw_vers":
            return completed(argv, "ProductName:\tmacOS\nProductVersion:\t26.2\n")
        if tool == "ditto":
            shutil.copytree(argv[1], argv[2], symlinks=True)
            for extra in self.volume_extras:  # what macOS may add to a mounted volume
                (Path(argv[2]).parent / extra).mkdir()
            return completed(argv)
        if tool == "hdiutil":
            if verb == "create":
                Path(argv[-1]).write_bytes(b"rw image")
            elif verb == "detach" and self.detach_failures:
                self.detach_failures -= 1
                raise DmgError("hdiutil detach failed (fake busy)")
            elif verb == "detach":
                # The fake volume is a plain directory; unmounting leaves it empty.
                mountpoint = Path(argv[-1])
                shutil.rmtree(mountpoint)
                mountpoint.mkdir()
            elif verb == "convert":
                self.image_format = argv[argv.index("-format") + 1]
                Path(argv[argv.index("-o") + 1]).write_bytes(b"compressed image")
                if callable(self.on_convert):
                    self.on_convert()
            elif verb == "imageinfo":
                return completed(argv, plistlib.dumps({
                    "Format": self.image_format, "Format Description": "fake",
                }).decode())
            return completed(argv)
        raise AssertionError(f"unexpected command {argv}")


class BuildDmgTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.app = make_app(self.root / "build")
        self.output = self.root / "installers"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def leftovers(self) -> list[str]:
        return sorted(path.name for path in self.output.glob(".dmg-build-*")) if self.output.exists() else []

    def test_names_outputs_and_writes_manifest(self) -> None:
        runner = FakeRunner()
        dmg = build_dmg.build_dmg(self.app, self.output, runner=runner)

        self.assertEqual(dmg, self.output / NAME)
        digest = hashlib.sha256(dmg.read_bytes()).hexdigest()
        self.assertEqual((self.output / f"{NAME}.sha256").read_text(), f"{digest}  {NAME}\n")
        manifest = json.loads((self.output / f"{NAME}.manifest.json").read_text())
        self.assertEqual(manifest["artifact"], NAME)
        self.assertEqual(manifest["dmg"]["sha256"], digest)
        self.assertEqual(manifest["dmg"]["size_bytes"], dmg.stat().st_size)
        self.assertEqual(manifest["dmg"]["format"], "ULFO")
        self.assertEqual(manifest["dmg"]["filesystem"], "HFS+")
        self.assertEqual(manifest["dmg"]["volume_entries"], ["Applications", "Seeknal Studio.app"])
        self.assertFalse(manifest["dmg"]["signed"])
        self.assertEqual(manifest["app"]["tree_sha256"], build_app.tree_sha256(self.app)[0])
        self.assertEqual(manifest["app"]["file_count"], 3)
        self.assertEqual(
            manifest["app"]["source_manifest_sha256"],
            build_app.sha256(self.app / "Contents" / "Resources" / "studio" / "source-manifest.json"),
        )
        self.assertEqual(manifest["app"]["signing"]["kind"], "unsigned")
        self.assertIsNone(manifest["app"]["signing"]["cdhash"])
        self.assertEqual(manifest["git"], {
            "head": HEAD, "head12": HEAD[:12], "dirty": False, "allow_dirty": False,
            "source": "app source-manifest.json",
            "checkout": {"head": HEAD, "head12": HEAD[:12], "dirty": False},
        })
        self.assertIn("ProductVersion:\t26.2", manifest["tools"]["sw_vers"])
        self.assertEqual(set(manifest["seconds"]), {"create", "copy", "convert", "verify", "total"})
        self.assertEqual(sorted(path.name for path in self.output.iterdir()),
                         sorted([NAME, f"{NAME}.sha256", f"{NAME}.manifest.json"]))

    def test_hdiutil_sequence_is_create_attach_copy_detach_convert_verify(self) -> None:
        runner = FakeRunner()
        build_dmg.build_dmg(self.app, self.output, runner=runner)

        hdiutil = [call for call in runner.calls if call[0] in {"hdiutil", "ditto"}]
        self.assertEqual(
            [call[1] if call[0] == "hdiutil" else "ditto" for call in hdiutil],
            ["create", "attach", "ditto", "detach", "convert", "verify", "imageinfo"],
        )
        create, attach, ditto, detach, convert = hdiutil[:5]
        # du reports 1000 KB: ceil(1000 * 1.2 / 1024) + 64 = 66 MB.
        self.assertEqual(create[2:10], ["-size", "66m", "-fs", "HFS+", "-volname", "Seeknal Studio 1.0.0", "-layout", "GPTSPUD"])
        mountpoint = attach[attach.index("-mountpoint") + 1]
        self.assertIn("-nobrowse", attach)
        self.assertEqual(ditto[1:], [str(self.app), str(Path(mountpoint) / "Seeknal Studio.app")])
        self.assertEqual(detach[2:], [mountpoint])
        self.assertEqual(convert[convert.index("-format") + 1], "ULFO")
        self.assertEqual(self.leftovers(), [])
        # The mountpoint is outside the output volume and removed afterwards.
        self.assertFalse(Path(mountpoint).is_relative_to(self.output))
        self.assertFalse(Path(mountpoint).parent.exists())

    def test_other_formats_are_passed_through(self) -> None:
        runner = FakeRunner()
        build_dmg.build_dmg(self.app, self.output, image_format="UDZO", runner=runner)
        manifest = json.loads((self.output / f"{NAME}.manifest.json").read_text())
        self.assertEqual(manifest["dmg"]["format"], "UDZO")
        with self.assertRaisesRegex(DmgError, "unsupported image format"):
            build_dmg.build_dmg(self.app, self.root / "other", image_format="UDRW", runner=FakeRunner())

    def test_refuses_to_overwrite_any_existing_output(self) -> None:
        for existing in (NAME, f"{NAME}.sha256", f"{NAME}.manifest.json"):
            with self.subTest(existing=existing):
                output = self.root / f"out-{len(existing)}"
                output.mkdir()
                (output / existing).write_text("keep me")
                runner = FakeRunner()
                with self.assertRaisesRegex(DmgError, "refusing to overwrite"):
                    build_dmg.build_dmg(self.app, output, runner=runner)
                self.assertEqual((output / existing).read_text(), "keep me")
                self.assertFalse(any(call[0] == "hdiutil" for call in runner.calls))

    def test_output_appearing_during_the_build_is_not_replaced(self) -> None:
        def race() -> None:
            (self.output / NAME).write_text("someone else's image")

        with self.assertRaisesRegex(DmgError, "refusing to overwrite"):
            build_dmg.build_dmg(self.app, self.output, runner=FakeRunner(on_convert=race))
        self.assertEqual((self.output / NAME).read_text(), "someone else's image")
        self.assertEqual(sorted(path.name for path in self.output.iterdir()), [NAME])

    def test_dirty_checkout_is_refused_unless_allowed_and_then_recorded(self) -> None:
        runner = FakeRunner(dirty=True)
        with self.assertRaisesRegex(DmgError, "packaging from a dirty checkout"):
            build_dmg.build_dmg(self.app, self.output, runner=runner)
        self.assertFalse(any(call[0] == "hdiutil" for call in runner.calls))

        # The app itself was built clean, so its image keeps the clean name.
        build_dmg.build_dmg(self.app, self.output, allow_dirty=True, runner=FakeRunner(dirty=True))
        manifest = json.loads((self.output / f"{NAME}.manifest.json").read_text())
        self.assertEqual(manifest["git"]["dirty"], False)
        self.assertEqual(manifest["git"]["checkout"]["dirty"], True)
        self.assertEqual(manifest["git"]["allow_dirty"], True)

    def test_name_and_label_come_from_the_app_build_not_the_checkout(self) -> None:
        # Built from a dirty tree; the checkout is clean now (say, after a stash).
        app = make_app(self.root / "dirty-build", dirty=True)
        with self.assertRaisesRegex(DmgError, "the app was built from a dirty checkout"):
            build_dmg.build_dmg(app, self.output, runner=FakeRunner())
        dmg = build_dmg.build_dmg(app, self.output, allow_dirty=True, runner=FakeRunner())
        self.assertEqual(DIRTY_NAME, dmg.name)
        manifest = json.loads((self.output / f"{DIRTY_NAME}.manifest.json").read_text())
        self.assertEqual((True, False), (manifest["git"]["dirty"], manifest["git"]["checkout"]["dirty"]))
        self.assertEqual(DIRTY_NAME, manifest["artifact"])

    def test_app_without_matching_git_state_or_sources_is_refused(self) -> None:
        cases = {
            "no git": (make_app(self.root / "no-git", head=None), "records no git state"),
            "other head": (make_app(self.root / "other-head", head="f" * 40), "built from ffffffffffff"),
        }
        changed = make_app(self.root / "changed")
        manifest = source_manifest()
        manifest["sources"]["launch.py"] = "0" * 64
        write_manifest(changed, manifest)
        cases["changed source"] = (changed, "sources differ from this checkout: launch.py")
        unreadable = make_app(self.root / "unreadable")
        (unreadable / "Contents" / "Resources" / "studio" / "source-manifest.json").write_text("{")
        cases["unreadable"] = (unreadable, "no readable source-manifest.json")
        for label, (app, message) in cases.items():
            with self.subTest(label):
                runner = FakeRunner()
                with self.assertRaisesRegex(DmgError, message):
                    build_dmg.build_dmg(app, self.output, allow_dirty=True, runner=runner)
                self.assertFalse(any(call[0] == "hdiutil" for call in runner.calls))
        self.assertFalse(self.output.exists())

    def test_every_tool_is_run_by_absolute_path(self) -> None:
        runner = FakeRunner()
        build_dmg.build_dmg(self.app, self.output, runner=runner)
        self.assertEqual(
            {"/usr/bin/hdiutil", "/usr/bin/ditto", "/usr/bin/codesign", "/usr/bin/git",
             "/usr/bin/sw_vers", "/usr/bin/du"},
            set(runner.argv0),
        )

    def test_volume_ignores_entries_macos_adds_but_not_others(self) -> None:
        real_listdir = os.listdir

        def listdir(path):
            # fseventsd may recreate its directory after the builder removed it.
            if Path(path).name == "mnt":
                (Path(path) / ".fseventsd").mkdir(exist_ok=True)
            return real_listdir(path)

        with patch.object(build_dmg.os, "listdir", side_effect=listdir):
            build_dmg.build_dmg(self.app, self.output, runner=FakeRunner(volume_extras=(".Trashes",)))
        manifest = json.loads((self.output / f"{NAME}.manifest.json").read_text())
        self.assertEqual(manifest["dmg"]["volume_entries"], ["Applications", "Seeknal Studio.app"])
        with self.assertRaisesRegex(DmgError, r"unexpected entries: \['Applications', 'Seeknal Studio.app', 'extra'\]"):
            build_dmg.build_dmg(self.app, self.root / "other", runner=FakeRunner(volume_extras=("extra",)))

    def test_publish_wraps_link_errors_and_keeps_no_partial_output(self) -> None:
        error = PermissionError(13, "Permission denied")
        with patch.object(build_dmg.os, "link", side_effect=error):
            with self.assertRaisesRegex(DmgError, f"cannot publish {NAME} into .*Permission denied"):
                build_dmg.build_dmg(self.app, self.output, runner=FakeRunner())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_detaches_and_cleans_up_when_the_copy_fails(self) -> None:
        runner = FakeRunner(fail="ditto")
        with self.assertRaisesRegex(DmgError, "ditto"):
            build_dmg.build_dmg(self.app, self.output, runner=runner)
        detaches = [call for call in runner.calls if call[:2] == ["hdiutil", "detach"]]
        attach = next(call for call in runner.calls if call[:2] == ["hdiutil", "attach"])
        self.assertEqual([call[-1] for call in detaches], [attach[attach.index("-mountpoint") + 1]])
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_detaches_when_conversion_fails_after_detach(self) -> None:
        runner = FakeRunner(fail="hdiutil convert")
        with self.assertRaisesRegex(DmgError, "convert"):
            build_dmg.build_dmg(self.app, self.output, runner=runner)
        # Already detached before convert: no second detach, nothing left behind.
        self.assertEqual(runner.verbs().count("hdiutil detach"), 1)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_busy_detach_is_retried_with_force(self) -> None:
        runner = FakeRunner(detach_failures=1)
        build_dmg.build_dmg(self.app, self.output, runner=runner)
        detaches = [call for call in runner.calls if call[:2] == ["hdiutil", "detach"]]
        self.assertEqual([("-force" in call) for call in detaches], [False, True])

    def test_a_detach_that_never_succeeds_keeps_the_work_directory(self) -> None:
        runner = FakeRunner(fail="ditto", detach_failures=2)
        stderr = io.StringIO()
        with self.assertRaisesRegex(DmgError, "detach"), contextlib.redirect_stderr(stderr):
            build_dmg.build_dmg(self.app, self.output, runner=runner)
        self.assertIn("image still attached at", stderr.getvalue())
        # The image may still be mounted inside it, so it is not deleted.
        self.assertEqual(len(self.leftovers()), 1)
        attach = next(call for call in runner.calls if call[:2] == ["hdiutil", "attach"])
        mount_root = Path(attach[attach.index("-mountpoint") + 1]).parent
        self.assertTrue(mount_root.is_dir())
        shutil.rmtree(mount_root)

    def test_forbidden_output_directories(self) -> None:
        for forbidden in build_dmg.FORBIDDEN_OUTPUTS:
            with self.subTest(forbidden=forbidden):
                runner = FakeRunner()
                with self.assertRaisesRegex(DmgError, "must not be under"):
                    build_dmg.build_dmg(self.app, forbidden / "nested", runner=runner)
                self.assertFalse(any(call[0] == "hdiutil" for call in runner.calls))

    def test_rejects_paths_that_are_not_the_studio_app(self) -> None:
        with self.assertRaisesRegex(DmgError, "built .app directory"):
            build_dmg.build_dmg(self.root / "missing.app", self.output, runner=FakeRunner())
        other = make_app(self.root / "other", "Other.app")
        with (other / "Contents" / "Info.plist").open("wb") as output:
            plistlib.dump({"CFBundleName": "Other", "CFBundleShortVersionString": "1"}, output)
        with self.assertRaisesRegex(DmgError, "not Seeknal Studio"):
            build_dmg.build_dmg(other, self.output, runner=FakeRunner())

    def test_artifact_name_is_always_unsigned(self) -> None:
        self.assertEqual(build_dmg.artifact_name("1.0.0", HEAD), NAME)
        self.assertEqual(build_dmg.artifact_name("1.0.0", HEAD, dirty=True), DIRTY_NAME)

    def test_signing_kind_classifies_codesign_output(self) -> None:
        cases = {
            "Signature=adhoc\nCodeDirectory flags=0x2(adhoc)": "adhoc",
            "Signature=adhoc\nCodeDirectory flags=0x20002(adhoc,linker-signed)": "linker-signed",
            "Authority=Developer ID Application: Example (TEAM)": "developer-id",
        }
        for detail, kind in cases.items():
            with self.subTest(kind=kind):
                runner = lambda argv, check=True: completed(argv, stderr=detail)  # noqa: E731
                self.assertEqual(build_dmg.signing_kind(self.app, runner)["kind"], kind)
        cdhash = "0123456789abcdef0123456789abcdef01234567"
        runner = lambda argv, check=True: completed(  # noqa: E731
            argv, stderr=f"Signature=adhoc\nCandidateCDHash sha256=ffff\nCDHash={cdhash}\n"
        )
        self.assertEqual(cdhash, build_dmg.signing_kind(self.app, runner)["cdhash"])


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("hdiutil"), "hdiutil is macOS only")
class RealImageTests(unittest.TestCase):
    def test_round_trip_through_a_real_image(self) -> None:
        def runner(argv: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
            if Path(argv[0]).name == "git":  # a clean, fixed checkout; everything else is real
                return completed(argv, HEAD + "\n" if "rev-parse" in argv else "")
            return build_dmg.run_tool(argv, check=check)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = make_app(root / "build")
            dmg = build_dmg.build_dmg(app, root / "installers", runner=runner)
            manifest = json.loads(dmg.with_name(dmg.name + ".manifest.json").read_text())
            mountpoint = root / "mnt"
            mountpoint.mkdir()
            subprocess.run(
                ["hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", str(mountpoint), str(dmg)],
                check=True, capture_output=True, timeout=120,
            )
            try:
                self.assertEqual(sorted(os.listdir(mountpoint)), ["Applications", "Seeknal Studio.app"])
                self.assertEqual(os.readlink(mountpoint / "Applications"), "/Applications")
                self.assertTrue(os.statvfs(mountpoint).f_flag & os.ST_RDONLY)
                mounted = build_app.tree_sha256(mountpoint / "Seeknal Studio.app")[0]
                self.assertEqual(mounted, build_app.tree_sha256(app)[0])
                self.assertEqual(mounted, manifest["app"]["tree_sha256"])
            finally:
                detached = subprocess.run(["hdiutil", "detach", str(mountpoint)], capture_output=True, timeout=120)
                if detached.returncode != 0:
                    subprocess.run(["hdiutil", "detach", "-force", str(mountpoint)], capture_output=True, timeout=120)
            self.assertEqual(manifest["dmg"]["format"], "ULFO")
            self.assertEqual(manifest["dmg"]["sha256"], build_app.sha256(dmg))


if __name__ == "__main__":
    unittest.main()
