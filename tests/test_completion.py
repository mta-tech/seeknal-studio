from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import studio_lint  # noqa: E402


HEADER = """kind: transform
name: x
inputs:
  - ref: source.orders
  - ref: source.customers
transform: |
"""


def copy_demo(destination: Path) -> Path:
    project = destination / "demo"
    shutil.copytree(ROOT / "demo", project, ignore=shutil.ignore_patterns("logs", ".omc", "target"))
    (project / "target").mkdir()
    (project / "target" / "run_state.json").write_text("{}")
    return project


def position(content: str, needle: str, offset: int | None = None) -> dict:
    index = content.rindex(needle) + (len(needle) if offset is None else offset)
    line = content.count("\n", 0, index)
    text = content[content.rfind("\n", 0, index) + 1:index]
    return {"line": line, "character": len(text.encode("utf-16-le")) // 2}


def labels(result: dict) -> list[str]:
    return [item["label"] for item in result["items"]]


class CompletionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project = copy_demo(Path(self.temporary.name))

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def complete(self, content: str, needle: str, offset: int | None = None) -> dict:
        return studio_lint.completion(
            self.project, "seeknal/transforms/x.yml", content,
            position(content, needle, offset),
        )

    def test_unclosed_ref_and_input_ref_offer_nodes(self) -> None:
        content = HEADER + "  SELECT * FROM ref('source.or\n"
        result = self.complete(content, "source.or")
        self.assertEqual("node", result["context"])
        self.assertIn("source.orders", labels(result))
        self.assertNotIn("source.customers", labels(result))
        self.assertEqual("source.orders", next(item for item in result["items"] if item["label"] == "source.orders")["insertText"])

        content = "kind: transform\nname: x\ninputs:\n  - ref: source.or\ntransform: SELECT 1\n"
        result = self.complete(content, "source.or")
        self.assertEqual("node", result["context"])
        self.assertIn("source.orders", labels(result))

    def test_table_context_includes_inputs_nodes_and_later_ctes(self) -> None:
        sql = (
            "  WITH first AS (SELECT 1),\n"
            "  later AS (SELECT 2)\n"
            "  SELECT * FROM \n"
        )
        result = self.complete(HEADER + sql, "FROM ")
        self.assertEqual("table", result["context"])
        self.assertIn("input_0", labels(result))
        self.assertIn("source.orders", labels(result))
        self.assertIn("first", labels(result))
        self.assertIn("later", labels(result))
        self.assertNotIn("__THIS__", labels(result))

        fake = self.complete(HEADER + "  SELECT 'WITH fake AS (' FROM \n", "FROM ")
        self.assertNotIn("fake", labels(fake))

    def test_lexer_ignores_keywords_and_ref_text_in_strings_and_comments(self) -> None:
        for sql, needle in (
            ("  SELECT 'FROM source.o", "source.o"),
            ("  SELECT 'ref(\"source.o", "source.o"),
            ("  SELECT 1 -- JOIN source.o", "source.o"),
            ("  SELECT 1 /* FROM source.o", "source.o"),
        ):
            with self.subTest(sql=sql):
                result = self.complete(HEADER + sql + "\n", needle)
                self.assertIsNone(result["context"])
                self.assertEqual([], result["items"])

    def test_table_context_wins_over_qualified_and_comma_requires_from_list(self) -> None:
        result = self.complete(HEADER + "  SELECT * FROM source.o\n", "source.o")
        self.assertEqual("table", result["context"])
        self.assertIn("source.orders", labels(result))

        select_list = self.complete(HEADER + "  SELECT amount, \n", ", ")
        self.assertEqual("column", select_list["context"])
        from_list = self.complete(HEADER + "  SELECT * FROM source.orders, \n", ", ")
        self.assertEqual("table", from_list["context"])
        nested = self.complete(HEADER + "  SELECT * FROM (SELECT * FROM source.orders, \n", ", ")
        self.assertEqual("table", nested["context"])

    def test_single_and_mapping_inputs_use_executor_table_forms(self) -> None:
        single = "kind: transform\nname: x\ninputs:\n  - ref: source.orders\ntransform: SELECT * FROM \n"
        self.assertIn("__THIS__", labels(self.complete(single, "FROM ")))
        mapping = "kind: transform\nname: x\ninputs:\n  o: ref:source.orders\ntransform: SELECT * FROM \n"
        result = self.complete(mapping, "FROM ")
        self.assertIn("$o", labels(result))
        self.assertNotIn("input_0", labels(result))

    def test_qualified_and_general_columns_use_visible_sources(self) -> None:
        qualified = HEADER + "  SELECT o. FROM source.orders AS o\n"
        result = self.complete(qualified, "o.")
        self.assertEqual("column", result["context"])
        self.assertIn("amount", labels(result))
        self.assertNotIn("customer_name", labels(result))
        amount = next(item for item in result["items"] if item["label"] == "amount")
        self.assertIn("integer", amount["detail"])
        self.assertIn("source.orders", amount["detail"])

        general = HEADER + "  SELECT am FROM source.orders o JOIN source.customers c ON true\n"
        result = self.complete(general, "am")
        self.assertIn("amount", labels(result))
        self.assertIn("customer_name", labels(result))

    def test_parse_failure_falls_back_to_input_columns(self) -> None:
        content = HEADER + "  SELECT am FROM (\n"
        result = self.complete(content, "am")
        self.assertIn("amount", labels(result))
        self.assertIn("customer_name", labels(result))
        self.assertTrue(all("not resolved" in item["detail"] for item in result["items"]))

    def test_unexpected_analysis_failure_is_not_hidden_by_fallback(self) -> None:
        content = HEADER + "  SELECT am FROM source.orders\n"
        with patch.object(studio_lint, "parse_sql", side_effect=RuntimeError("analysis defect")):
            with self.assertRaisesRegex(RuntimeError, "analysis defect"):
                self.complete(content, "am")

    def test_general_columns_include_reusable_select_aliases(self) -> None:
        content = HEADER + "  SELECT amount AS total, to FROM source.orders\n"
        result = self.complete(content, "to")
        alias = next(item for item in result["items"] if item["label"] == "total")
        self.assertEqual("alias", alias["kind"])

    def test_blank_line_inside_literal_block_is_eligible_at_column_zero(self) -> None:
        content = HEADER + "  SELECT amount FROM source.orders\n\n"
        result = studio_lint.completion(
            self.project, "seeknal/transforms/x.yml", content,
            {"line": 7, "character": 0},
        )
        self.assertEqual("column", result["context"])
        self.assertIn("amount", labels(result))

    def test_outside_block_indent_and_inexact_scalar_offer_nothing(self) -> None:
        content = HEADER + "  SELECT amount\n"
        result = studio_lint.completion(
            self.project, "seeknal/transforms/x.yml", content,
            {"line": 6, "character": 0},
        )
        self.assertIsNone(result["context"])
        self.assertEqual([], result["items"])

        folded = "kind: transform\nname: x\ninputs: []\ntransform: >\n  SELECT amount\n"
        result = self.complete(folded, "amount")
        self.assertIsNone(result["context"])

    def test_replace_range_is_utf16_and_only_replaces_column_word(self) -> None:
        content = HEADER + "  SELECT '😀', o.am FROM source.orders o\n"
        result = self.complete(content, "am")
        line = result["replace"]["start"]["line"]
        line_text = content.split("\n")[line]
        start = result["replace"]["start"]["character"]
        end = result["replace"]["end"]["character"]
        self.assertEqual("am", line_text.encode("utf-16-le")[start * 2:end * 2].decode("utf-16-le"))

    def test_candidates_are_capped_and_project_python_is_never_imported(self) -> None:
        marker = self.project / "imported"
        (self.project / "seeknal" / "unsafe.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('bad')\n"
        )
        index = studio_lint.ProjectIndex(self.project)
        for number in range(205):
            node = f"source.extra_{number:03}"
            index.nodes.add(node)
            index.meta[node] = {"kind": "source", "columns": None, "types": {}, "path": f"seeknal/{number}.yml"}
        index.by_lower = {node.lower(): node for node in index.nodes}
        content = HEADER + "  SELECT * FROM \n"
        result = studio_lint.completion(
            self.project, "seeknal/transforms/x.yml", content,
            position(content, "FROM "), index,
        )
        self.assertEqual(200, len(result["items"]))
        self.assertTrue(result["isIncomplete"])
        self.assertFalse(marker.exists())

    def test_table_listing_does_not_resolve_every_node_schema(self) -> None:
        content = HEADER + "  SELECT * FROM \n"
        with patch.object(studio_lint.SchemaResolver, "schema", side_effect=AssertionError("schema read")):
            result = self.complete(content, "FROM ")
        self.assertEqual("table", result["context"])
        self.assertIn("source.orders", labels(result))


if __name__ == "__main__":
    unittest.main()
