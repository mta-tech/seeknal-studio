"""Draft preview must accept the same declared-input table forms as pipeline runs."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime_resolver import resolve_runtime  # noqa: E402
from engine_bridge import _input_table_replacements, _rewrite_input_tables, extract_sql  # noqa: E402


class DraftPreviewRefsTests(unittest.TestCase):
    def test_ast_mapping_preserves_literals_ctes_aliases_and_repairs_qualifiers(self):
        mapping = {"source.orders": "input_0", "source_orders": "input_0"}
        sql, changes = _rewrite_input_tables(
            "SELECT source.orders.amount, 'source.orders' AS literal FROM source.orders", mapping,
        )
        self.assertIn('"input_0".amount', sql)
        self.assertIn("'source.orders' AS literal", sql)
        self.assertEqual([{"from": "source.orders", "to": "input_0"}], changes)
        bare_qualifier, _ = _rewrite_input_tables("SELECT orders.amount FROM source.orders", mapping)
        self.assertIn('"input_0".amount', bare_qualifier)
        external, changes = _rewrite_input_tables("SELECT * FROM outside.source.orders", mapping)
        self.assertEqual([], changes)
        self.assertIn("outside.source.orders", external)
        external_column, _ = _rewrite_input_tables("SELECT outside.source.orders.amount FROM source.orders", mapping)
        self.assertIn("outside.source.orders.amount", external_column)
        cte, changes = _rewrite_input_tables(
            "WITH source_orders AS (SELECT 1 AS amount) SELECT amount FROM source_orders", mapping,
        )
        self.assertEqual([], changes)
        literal_template, _ = _rewrite_input_tables("SELECT '{{ literal }}' AS text", {})
        self.assertIn("'{{ literal }}'", literal_template)
        with self.assertRaisesRegex(ValueError, "unresolved"):
            _rewrite_input_tables("SELECT {{ traffic.idCol }} FROM source.orders", mapping)
        self.assertNotIn("input_0", cte)
        named, changes = _rewrite_input_tables("SELECT o.amount FROM ref('source.orders') o", mapping)
        self.assertIn("ref('source.orders')", named)
        self.assertIn("o.amount", named)
        self.assertEqual([], changes)
        for sql in ("SELECT 1; SELECT 2", "DELETE FROM source.orders"):
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, "single query"):
                _rewrite_input_tables(sql, mapping)
        for sql in (
            "WITH input_0 AS (SELECT 1 AS not_a_real_column) SELECT source.orders.not_a_real_column FROM source.orders",
            "SELECT source.orders.amount FROM source.orders JOIN other_table AS input_0 ON true",
        ):
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, "shadowed"):
                _rewrite_input_tables(sql, mapping)

    def test_colliding_legacy_names_fail_closed_in_preview_and_repl(self):
        refs = ["source.a_b", "source_a.b"]
        for preview in (True, False):
            with self.subTest(preview=preview), self.assertRaisesRegex(ValueError, "conflicting"):
                _input_table_replacements(refs, preview=preview)
        content = "kind: transform\nname: example\ninputs:\n  - ref: source.a_b\n  - ref: source_a.b\ntransform: SELECT 1\n"
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            with self.assertRaisesRegex(ValueError, "conflicting"):
                extract_sql(project, "seeknal/transforms/example.yml", content)

    def validate(self, project, path, *, rejected=False):
        environment = {key: value for key, value in os.environ.items()
                       if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
                                      "ATLAS_API_URL", "ATLAS_PORTAL_URL"}}
        result = subprocess.run(
            [str(resolve_runtime().python), str(ROOT / "engine_bridge.py"), "validate-draft",
             str(project), path, "refs-regression"], cwd=project, env=environment,
            capture_output=True, text=True, timeout=30,
        )
        marker = "__SEEKNAL_STUDIO_VALIDATION_refs-regression__="
        if rejected:
            self.assertNotEqual(0, result.returncode, result.stdout)
            self.assertIn(rejected if isinstance(rejected, str) else "shadowed", result.stdout + result.stderr)
            self.assertNotIn(marker, result.stdout, "rejected query emitted an approval result")
            return None
        self.assertEqual(0, result.returncode, result.stderr + result.stdout)
        self.last_output = result.stdout
        return json.loads(next(line[len(marker):] for line in result.stdout.splitlines() if line.startswith(marker)))

    def test_qualified_demo_preview_passes_without_mutating_reviewed_bytes_or_running(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = (Path(temporary) / "project").resolve()
            shutil.copytree(ROOT / "demo", project,
                            ignore=shutil.ignore_patterns("target", ".seeknal", "logs", "__pycache__", ".omc"))
            drafts = project / ".seeknal" / "drafts"
            drafts.mkdir(parents=True)
            source = project / "seeknal/transforms/clean_orders.yml"
            draft = drafts / "draft_transform_clean_orders.yml"
            draft.write_bytes(source.read_bytes() + b"\n# reviewed change\n")
            before = hashlib.sha256(draft.read_bytes()).hexdigest()
            result = self.validate(project, draft.relative_to(project).as_posix())
            self.assertTrue(result["validation_passed"], result)
            self.assertTrue(result["preview_available"])
            self.assertGreater(result["preview"]["row_count"], 0)
            self.assertEqual(before, hashlib.sha256(draft.read_bytes()).hexdigest())
            self.assertEqual(source.read_bytes() + b"\n# reviewed change\n", draft.read_bytes())
            self.assertFalse((project / "target").exists(), "preview implicitly ran/materialized the pipeline")

            # A real invalid column must still block approval after table normalization.
            draft.write_text(draft.read_text().replace("o.amount", "o.not_a_real_column"))
            invalid = self.validate(project, draft.relative_to(project).as_posix())
            self.assertFalse(invalid["validation_passed"], invalid)
            self.assertFalse(invalid["preview_available"])
            self.assertFalse((project / "target").exists())

    def test_common_templates_resolve_once_before_sql_mapping(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = (Path(temporary) / "project").resolve()
            shutil.copytree(ROOT / "demo", project,
                            ignore=shutil.ignore_patterns("target", ".seeknal", "logs", "__pycache__", ".omc"))
            drafts = project / ".seeknal/drafts"
            drafts.mkdir(parents=True)
            common = project / "seeknal/common"
            common.mkdir()
            config = common / "sources.yml"
            config.write_text("sources:\n  - id: traffic\n    ref: source.orders\n    params:\n      idCol: amount\n")
            draft = drafts / "draft_transform_templated.yml"
            original = "kind: transform\nname: templated\ninputs:\n  - ref: source.orders\ntransform: |\n  SELECT {{ traffic.idCol }} FROM source.orders\n"
            draft.write_text(original)
            relative = draft.relative_to(project).as_posix()
            passed = self.validate(project, relative)
            self.assertTrue(passed["validation_passed"], passed)
            self.assertEqual(original, draft.read_text())
            config.write_text(config.read_text().replace("idCol: amount", "idCol: definitely_missing"))
            invalid = self.validate(project, relative)
            self.assertFalse(invalid["validation_passed"], invalid)
            self.assertEqual(original, draft.read_text())

            # Preserve the SDK's one-pass semantics when a config value itself
            # contains a quoted template; a second expansion would change data.
            config.write_text("sources:\n  - id: traffic\n    ref: source.orders\n    params:\n      idCol: amount\n      expression: \"'{{ traffic.idCol }}'\"\n")
            draft.write_text(original.replace("traffic.idCol", "traffic.expression"))
            literal = self.validate(project, relative)
            self.assertTrue(literal["validation_passed"], literal)
            self.assertIn("{{ traffic.idCol }}", self.last_output)
            draft.write_text(original.replace("traffic.idCol", "traffic.undefined"))
            self.validate(project, relative, rejected="Unknown common config key")
            self.assertFalse((project / "target").exists())
            draft.write_text(
                "kind: transform\nname: clean_orders\ninputs:\n  - ref: source.orders\ntransform: |\n"
                "  SELECT orders.amount FROM source.orders\n"
            )
            bare = self.validate(project, draft.relative_to(project).as_posix())
            self.assertTrue(bare["validation_passed"], bare)
            draft.write_text(
                "kind: transform\nname: clean_orders\ninputs:\n  - ref: source.orders\ntransform: |\n"
                "  WITH input_0 AS (SELECT 1 AS not_a_real_column)\n"
                "  SELECT source.orders.not_a_real_column FROM source.orders\n"
            )
            self.validate(project, draft.relative_to(project).as_posix(), rejected=True)
            self.assertFalse((project / "target").exists())


if __name__ == "__main__":
    unittest.main()
