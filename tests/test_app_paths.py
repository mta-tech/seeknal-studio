from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

import app_paths
from app_paths import ensure_user_demo, inside_app_bundle, studio_support_dir

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_FILES = {
    ".seeknal-studio-demo": "synthetic\n",
    "seeknal_project.yml": "name: demo\n",
    "data/orders.csv": "id\n1\n",
    "seeknal/sources/orders.yml": "kind: source\n",
}


def tree_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class FakeBundle:
    """An app layout whose demo template sits where the builder puts it."""

    def __init__(self, root: Path, name: str = "Seeknal Studio.app") -> None:
        self.app = root / name
        self.studio = self.app / "Contents" / "Resources" / "studio"
        self.demo = self.studio / "demo"
        for relative, content in TEMPLATE_FILES.items():
            path = self.demo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)


class InsideAppBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.bundle = FakeBundle(self.root)

    def test_paths_in_the_bundle_are_recognised(self) -> None:
        for path in (
            self.bundle.app, self.bundle.app / "Contents", self.bundle.demo,
            self.bundle.app / "Contents" / "Resources" / "not-created-yet",
            self.root / "Other.APP" / "contents" / "x",
        ):
            with self.subTest(path=path):
                self.assertTrue(inside_app_bundle(path))
                self.assertTrue(inside_app_bundle(str(path)))

    def test_ordinary_paths_and_app_named_folders_without_contents_are_not(self) -> None:
        plain = self.root / "projects" / "demo"
        plain.mkdir(parents=True)
        named = self.root / "notes.app" / "project"
        named.mkdir(parents=True)
        for path in (plain, named, self.root, ROOT / "demo"):
            with self.subTest(path=path):
                self.assertFalse(inside_app_bundle(path))

    def test_links_into_a_bundle_are_resolved(self) -> None:
        linked_project = self.root / "linked-demo"
        linked_project.symlink_to(self.bundle.demo, target_is_directory=True)
        linked_app = self.root / "Applications" / "Studio"
        linked_app.parent.mkdir()
        linked_app.symlink_to(self.bundle.app, target_is_directory=True)
        self.assertTrue(inside_app_bundle(linked_project))
        self.assertTrue(inside_app_bundle(linked_app / "Contents" / "Resources" / "studio" / "demo"))
        relative = os.path.relpath(self.bundle.demo, Path.cwd())
        self.assertTrue(inside_app_bundle(relative))

    def test_contents_by_name_alone_counts_only_on_macos(self) -> None:
        unmade = self.root / "Other.app" / "contents" / "project"
        made = self.root / "Real.app" / "Contents"
        made.mkdir(parents=True)
        with mock.patch.object(app_paths.sys, "platform", "linux"):
            # An ordinary Linux folder may be called X.app/contents.
            self.assertFalse(inside_app_bundle(unmade))
            self.assertTrue(inside_app_bundle(made / "project"))
        with mock.patch.object(app_paths.sys, "platform", "darwin"):
            self.assertTrue(inside_app_bundle(unmade))

    def test_a_location_that_cannot_be_checked_is_refused_with_a_reason(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root reads any directory")
        locked = self.root / "locked"
        project = locked / "Studio.app" / "project"
        project.mkdir(parents=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        refusal = app_paths.app_bundle_refusal(project)
        self.assertRegex(refusal, r"^cannot check whether .*project is inside an application bundle: .*Permission denied")
        self.assertTrue(inside_app_bundle(project))
        import project_service

        with self.assertRaisesRegex(ValueError, "project location is refused: cannot check whether"):
            project_service.validate_project(str(project))


class EnsureUserDemoTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bundle = FakeBundle(self.root)
        environment = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.support = (
            self.home / "Library" / "Application Support" / "Seeknal Studio"
            if sys.platform == "darwin" else self.home / ".config" / "seeknal-studio"
        )
        self.expected = self.support / "Demo"

    def leftovers(self) -> list[str]:
        return sorted(path.name for path in self.support.glob(".Demo.tmp-*"))

    def test_support_dir_follows_home(self) -> None:
        self.assertEqual(self.support, studio_support_dir())

    def test_first_run_copies_the_template_privately_and_atomically(self) -> None:
        demo = ensure_user_demo(self.bundle.demo)
        self.assertEqual(self.expected, demo)
        self.assertEqual(tree_hashes(self.bundle.demo), tree_hashes(demo))
        self.assertEqual(set(TEMPLATE_FILES), set(tree_hashes(demo)))
        self.assertEqual(0o700, stat.S_IMODE(demo.stat().st_mode))
        self.assertEqual([], self.leftovers())

    def test_second_run_reuses_the_copy_and_keeps_user_edits(self) -> None:
        demo = ensure_user_demo(self.bundle.demo)
        edited = demo / "seeknal_project.yml"
        edited.write_text("name: edited\n")
        (demo / "target").mkdir()
        before = (demo.stat().st_ino, edited.stat().st_ino, edited.stat().st_mtime_ns)
        self.assertEqual(demo, ensure_user_demo(self.bundle.demo))
        self.assertEqual(before, (demo.stat().st_ino, edited.stat().st_ino, edited.stat().st_mtime_ns))
        self.assertEqual("name: edited\n", edited.read_text())
        self.assertTrue((demo / "target").is_dir())

    def test_an_existing_demo_is_never_refreshed_from_a_changed_template(self) -> None:
        self.expected.mkdir(parents=True)
        (self.expected / "seeknal_project.yml").write_text("name: mine\n")
        (self.bundle.demo / "seeknal_project.yml").write_text("name: newer template\n")
        (self.bundle.demo / "data" / "new.csv").write_text("id\n")
        self.assertEqual(self.expected, ensure_user_demo(self.bundle.demo))
        self.assertEqual({"seeknal_project.yml"}, set(tree_hashes(self.expected)))
        self.assertEqual("name: mine\n", (self.expected / "seeknal_project.yml").read_text())

    def test_read_only_template_is_copied_into_a_writable_demo(self) -> None:
        paths = sorted(self.bundle.app.rglob("*"), key=lambda path: len(path.parts), reverse=True)
        for path in [*paths, self.bundle.app]:
            path.chmod(path.stat().st_mode & ~0o222)
        self.addCleanup(lambda: [path.chmod(path.stat().st_mode | 0o200) for path in [self.bundle.app, *paths]])
        before = tree_hashes(self.bundle.demo)
        demo = ensure_user_demo(self.bundle.demo)
        self.assertEqual(before, tree_hashes(demo))
        self.assertEqual(before, tree_hashes(self.bundle.demo))
        for path in demo.rglob("*"):
            self.assertTrue(path.stat().st_mode & stat.S_IWUSR, path)
        (demo / "target").mkdir()

    def test_unsafe_destinations_are_refused(self) -> None:
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.support.mkdir(parents=True)
        self.expected.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "demo project path is unsafe"):
            ensure_user_demo(self.bundle.demo)
        self.expected.unlink()
        self.expected.write_text("not a directory\n")
        with self.assertRaisesRegex(RuntimeError, "demo project path is unsafe"):
            ensure_user_demo(self.bundle.demo)
        self.assertEqual([], list(elsewhere.iterdir()))

    def test_symlinked_support_dir_is_refused(self) -> None:
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.support.parent.mkdir(parents=True)
        self.support.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "state path is unsafe"):
            ensure_user_demo(self.bundle.demo)
        self.assertEqual([], list(elsewhere.iterdir()))

    def test_template_links_fail_without_leaving_a_partial_demo(self) -> None:
        outside = self.root / "outside.csv"
        outside.write_text("secret\n")
        (self.bundle.demo / "data" / "linked.csv").symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, "regular files"):
            ensure_user_demo(self.bundle.demo)
        self.assertFalse(self.expected.exists())
        self.assertEqual([], self.leftovers())

    def test_missing_template_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "bundled demo is missing"):
            ensure_user_demo(self.root / "absent")
        self.assertFalse(self.expected.exists())

    def test_unwritable_support_dir_fails_clearly(self) -> None:
        self.support.mkdir(parents=True)
        self.support.chmod(0o500)
        self.addCleanup(self.support.chmod, 0o700)
        with self.assertRaisesRegex(RuntimeError, "cannot copy the demo project to"):
            ensure_user_demo(self.bundle.demo)
        self.assertFalse(self.expected.exists())

    def test_losing_a_first_launch_race_keeps_the_winner_and_cleans_up(self) -> None:
        rename = os.rename

        def racing_rename(source, destination):
            shutil.copytree(self.bundle.demo, destination)
            (Path(destination) / "winner").write_text("first\n")
            return rename(source, destination)

        with mock.patch.object(app_paths.os, "rename", side_effect=racing_rename):
            demo = ensure_user_demo(self.bundle.demo)
        self.assertEqual(self.expected, demo)
        self.assertEqual("first\n", (demo / "winner").read_text())
        self.assertEqual([], self.leftovers())


class BundledServiceTests(unittest.TestCase):
    """server.py in an app layout never falls back to, or opens, the bundled demo."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.bundle = FakeBundle(Path(temporary.name).resolve())
        self.server = self.bundle.studio / "server.py"
        shutil.copyfile(ROOT / "server.py", self.server)

    def load(self, environ: dict[str, str]) -> None:
        spec = importlib.util.spec_from_file_location("bundled_server_under_test", self.server)
        module = importlib.util.module_from_spec(spec)
        clean = {key: value for key, value in os.environ.items() if key != "SEEKNAL_STUDIO_PROJECT"}
        with mock.patch.dict(os.environ, {**clean, **environ}, clear=True):
            spec.loader.exec_module(module)

    def test_missing_project_is_fatal_instead_of_the_bundled_demo(self) -> None:
        with self.assertRaisesRegex(SystemExit, "needs SEEKNAL_STUDIO_PROJECT"):
            self.load({})

    def test_project_inside_the_bundle_is_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "inside an application bundle"):
            self.load({"SEEKNAL_STUDIO_PROJECT": str(self.bundle.demo)})


if __name__ == "__main__":
    unittest.main()
