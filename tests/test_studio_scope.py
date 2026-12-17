from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import studio_scope  # noqa: E402
from trusted_server import trust_own_project  # noqa: E402


def write(path: Path, text: str = "x: 1\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class StudioScopeTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.project = Path(self.tempdir.name) / "proj"
        write(self.project / "seeknal_project.yml", "name: p\n")
        write(self.project / "seeknal/transforms/a.yml", "kind: transform\nname: a\n")
        write(self.project / "config/units.yaml", "units: [UNIT1]\n")
        write(self.project / "lib/bk/parse.py", "OWNER_COLUMN = 'owner_phone'\n")
        write(self.project / "tests/test_parse.py", "def test_x():\n    pass\n")
        write(self.project / "target/intermediate/out.yml", "owner_phone: 0812\n")
        write(self.project / ".env", "PG_PASSWORD=secret\n")
        write(self.project / "config/.env.local", "X=1\n")
        write(self.project / "profiles.yml", "connections: {}\n")
        write(self.project / "inbox/raw.yml", "buyer: Shop A\n")
        outside = write(Path(self.tempdir.name) / "outside/leak.yaml", "secret: 1\n")
        (self.project / "config/linked.yaml").symlink_to(outside)

    def tearDown(self):
        self.tempdir.cleanup()

    def configure(self, text: str):
        write(self.project / studio_scope.CONFIG_NAME, text)

    def test_without_config_scope_is_unchanged(self):
        self.assertEqual(["seeknal/transforms/a.yml", "seeknal_project.yml"], studio_scope.scoped_files(self.project))
        self.assertFalse(studio_scope.in_scope(self.project, "config/units.yaml"))

    def test_editable_globs_add_files_but_never_secrets_outputs_or_symlinks(self):
        self.configure("editable:\n  - config/*\n  - lib/**/*.py\n  - tests/**/*.py\n  - '**/*.yml'\n  - '*'\n")
        extras = studio_scope.extra_files(self.project)
        self.assertIn("config/units.yaml", extras)
        self.assertIn("lib/bk/parse.py", extras)
        self.assertIn("tests/test_parse.py", extras)
        self.assertIn(studio_scope.CONFIG_NAME, extras)
        self.assertIn("inbox/raw.yml", extras)  # explicitly globbed by '**/*.yml'
        for blocked in ("target/intermediate/out.yml", ".env", "config/.env.local", "profiles.yml", "config/linked.yaml"):
            self.assertNotIn(blocked, extras)
        self.assertNotIn("seeknal/transforms/a.yml", extras)  # keeps its dry-run flow

    def test_invalid_config_is_reported_and_ignored(self):
        for text, fragment in (
            ("editable: ['../x/*.yaml']\n", "'..'"),
            ("editable: ['lib/**.py']\n", "whole path segment"),
            ("editable: ['./']\n", "segments"),
            ("editable: ['config/[ab']\n", "unclosed"),
            ("editable: ['/etc/*']\n", "relative"),
            ("pii_columns: ['a;drop']\n", "column name"),
            ("other: 1\n", "unknown keys"),
            ("- a\n", "mapping"),
        ):
            with self.subTest(text=text):
                self.configure(text)
                config = studio_scope.load_config(self.project)
                self.assertIn(fragment, config["error"])
                self.assertEqual([], config["editable"])

    def test_case_variants_symlinked_dirs_and_secret_names_stay_out(self):
        write(self.project / "target/manifest.yml", "x: 1\n")
        write(self.project / ".seeknal/state/s.yml", "x: 1\n")
        write(self.project / "config/profiles.prod.yml", "password: p\n")
        write(self.project / "config/secrets.yaml", "k: v\n")
        write(self.project / "config/db_credentials.yml", "k: v\n")
        self.configure("editable:\n  - TARGET/*.yml\n  - .SEEKNAL/**/*.yml\n  - SEEKNAL/**/*.yml\n  - config/*\n")
        extras = studio_scope.extra_files(self.project)
        self.assertEqual(["config/units.yaml", studio_scope.CONFIG_NAME], extras)
        # a symlinked pipeline folder is not read by the agent
        outside = write(Path(self.tempdir.name) / "elsewhere/seeknal/transforms/x.yml", "secret: 1\n").parents[1]
        shutil.rmtree(self.project / "seeknal")
        (self.project / "seeknal").symlink_to(outside, target_is_directory=True)
        self.assertNotIn("seeknal/transforms/x.yml", studio_scope.scoped_files(self.project))
        self.assertIsNone(studio_scope.read(self.project, "seeknal/transforms/x.yml"))

    def test_agent_read_and_search_stay_in_scope(self):
        self.configure("editable:\n  - config/*.yaml\n  - lib/**/*.py\n")
        self.assertIn("UNIT1", studio_scope.read(self.project, "config/units.yaml"))
        for path in ("target/intermediate/out.yml", ".env", "profiles.yml", "inbox/raw.yml", "../outside/leak.yaml", "config/linked.yaml"):
            self.assertIsNone(studio_scope.read(self.project, path), path)
        found = studio_scope.search(self.project, "owner_phone|buyer|secret")
        self.assertIn("lib/bk/parse.py:1", found)
        self.assertNotIn("target/", found)
        self.assertNotIn("inbox/", found)
        self.assertNotIn(".env", found)
        self.assertIn("Invalid regex", studio_scope.search(self.project, "("))

    def test_mask_table_masks_configured_columns_case_insensitively(self):
        self.configure("pii_columns: [Owner_Phone, buyer_name_raw]\n")
        rows, masked = studio_scope.mask_table(
            self.project, ["id", "owner_phone", "BUYER_NAME_RAW"], [["1", "0812", None], ["2", None, "Shop A"]]
        )
        self.assertEqual(["owner_phone", "BUYER_NAME_RAW"], masked)
        self.assertEqual([["1", studio_scope.MASK, None], ["2", None, studio_scope.MASK]], rows)
        rows, masked = studio_scope.mask_table(self.project, [{"name": "owner_phone"}], [{"owner_phone": "0812"}])
        self.assertEqual([{"owner_phone": studio_scope.MASK}], rows)
        self.assertEqual((["x"], []), studio_scope.mask_table(self.project, ["id"], ["x"]))


class ServerScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.project = Path(cls.tempdir.name) / "demo"
        shutil.copytree(ROOT / "demo", cls.project)
        write(cls.project / "config/units.yaml", "units: [UNIT1]\n")
        write(cls.project / studio_scope.CONFIG_NAME, "editable: [config/*.yaml]\npii_columns: [customer_name]\n")
        cls.old_project = os.environ.get("SEEKNAL_STUDIO_PROJECT")
        os.environ["SEEKNAL_STUDIO_PROJECT"] = str(cls.project)
        spec = importlib.util.spec_from_file_location("studio_server_scope_test", ROOT / "server.py")
        assert spec is not None and spec.loader is not None
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)
        trust_own_project(cls.server)

    @classmethod
    def tearDownClass(cls):
        if cls.old_project is None:
            os.environ.pop("SEEKNAL_STUDIO_PROJECT", None)
        else:
            os.environ["SEEKNAL_STUDIO_PROJECT"] = cls.old_project
        cls.tempdir.cleanup()

    def test_a_bad_glob_never_breaks_the_file_listing(self):
        config = self.project / studio_scope.CONFIG_NAME
        original = config.read_text(encoding="utf-8")
        try:
            config.write_text("editable: ['lib/**.py', './']\n", encoding="utf-8")
            studio_scope.invalidate(self.project)
            paths = {item["path"] for item in self.server.project_files()}
            self.assertIn("seeknal/transforms/customer_ltv.yml", paths)
            self.assertIn(studio_scope.CONFIG_NAME, paths)  # still openable, so it can be fixed
            self.assertIsNotNone(self.server.safe_file(studio_scope.CONFIG_NAME))
            self.assertIn("whole path segment", self.server.studio_config_status()["error"])
            self.server.project_fingerprint()
        finally:
            config.write_text(original, encoding="utf-8")
            studio_scope.invalidate(self.project)

    def test_editable_extras_are_listed_saveable_and_fingerprinted(self):
        files = {item["path"]: item["kind"] for item in self.server.project_files()}
        self.assertEqual("support", files["config/units.yaml"])
        self.assertIsNotNone(self.server.safe_file("config/units.yaml"))
        self.assertIsNone(self.server.safe_file("data/orders.csv"))
        before = self.server.project_fingerprint()
        (self.project / "config/units.yaml").write_text("units: [UNIT1, UNIT2]\n", encoding="utf-8")
        self.assertNotEqual(before, self.server.project_fingerprint())
        status = self.server.studio_config_status()
        self.assertEqual((1, 1, None), (status["editable_files"], status["pii_columns"], status["error"]))

    def test_materialization_failures_are_detected_from_seeknal_logs(self):
        logs = (
            "2026-12-11 22:07:32 - ERROR - Failed to materialize transform.parse_nota[0]:postgresql: No 'connections'\n"
            "2026-12-11 22:07:32 - WARNING - Materialized node 'transform.parse_nota': 0/1 succeeded\n"
            "2026-12-11 22:07:33 - WARNING - Materialized node 'transform.sell_in': 1/2 succeeded\n"
            "2026-12-11 22:25:57 - INFO - Materialized node 'transform.drive_pull' to 1/1 targets\n"
            "  SUCCESS in 2.50s\n"
        )
        self.assertEqual(["transform.parse_nota", "transform.sell_in"], self.server.materialization_failures(logs))
        other = "ERROR - Failed to materialize node 'transform.match_outlet': connection refused\n"
        self.assertEqual(["transform.match_outlet"], self.server.materialization_failures(other))
        self.assertEqual(({"transform.a"}, set()), self.server.scan_materialization("Materialized node 'transform.a' to 0/1 targets"))
        self.assertEqual((set(), {"transform.b"}), self.server.scan_materialization("Materialized node 'transform.b' to 2/2 targets"))
        self.assertEqual([], self.server.materialization_failures("  SUCCESS in 0.01s\n"))

    def test_job_logs_never_keep_connection_passwords(self):
        env = write(self.project / ".env", "PG_PASSWORD='s3cret-value-1'\nPG_HOST=localhost\n")
        profile = write(self.project / "profiles.yml", "connections:\n  db:\n    password: literal-pass-99  # inline\n    user: u\n    token: ${TOKEN}\n")
        try:
            secrets = self.server.project_secret_values()
            self.assertIn("s3cret-value-1", secrets)
            self.assertIn("literal-pass-99", secrets)
            self.assertNotIn("${TOKEN}", secrets)
            self.assertNotIn("localhost", secrets)
            line = ('WARNING - Unable to connect to Postgres at "host=localhost port=55432 dbname=x '
                    'user=analyst password=s3cret-value-1 sslmode=prefer" postgresql://analyst:other-pass@db:5432/x '
                    'copy of s3cret-value-1 Password: "two words"')
            redacted = self.server.redact_job_log(line, secrets)
            for leaked in ("s3cret-value-1", "other-pass", "two words"):
                self.assertNotIn(leaked, redacted)
            self.assertIn("host=localhost port=55432", redacted)
            self.assertIn("postgresql://analyst:[redacted]@db:5432/x", redacted)
        finally:
            env.unlink()
            profile.unlink()

    def test_run_commands_use_the_project_profile(self):
        self.assertIsNone(self.server.project_profile())
        profile = write(self.project / "profiles.yml", "connections: {}\n")
        try:
            self.assertEqual(profile.resolve(), self.server.project_profile().resolve())
        finally:
            profile.unlink()


if __name__ == "__main__":
    unittest.main()
