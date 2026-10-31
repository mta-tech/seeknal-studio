from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import studio_lint  # noqa: E402

CLEAN_ORDERS = "seeknal/transforms/clean_orders.yml"
TRANSFORM = """kind: transform
name: x
inputs:
  - ref: source.orders
  - ref: source.customers
transform: |
"""


def clean_environment() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("ATLAS_")}
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        environment.pop(name, None)
    return environment


def copy_demo(destination: Path) -> Path:
    project = destination / "demo"
    shutil.copytree(ROOT / "demo", project, ignore=shutil.ignore_patterns("logs", ".omc", "target"))
    (project / "target").mkdir()
    (project / "target" / "run_state.json").write_text("{}")
    return project


def copy_demo_with_target(destination: Path) -> Path:
    """The demo with a last-run output for source.orders, as in the running app
    (demo/target/ is not in git, so the Parquet file is written here)."""
    import pyarrow as arrow
    import pyarrow.parquet as parquet

    project = copy_demo(destination)
    (project / "target" / "intermediate").mkdir()
    parquet.write_table(arrow.table({
        "order_id": ["o1"], "customer_id": ["c1"], "amount": arrow.array([10], arrow.int64()),
        "status": ["paid"], "ordered_at": arrow.array([0], arrow.date32()),
    }), project / "target" / "intermediate" / "source_orders.parquet")
    return project


def hover(result: dict, content: str, needle: str, occurrence: int = 0, offset: int = 0) -> dict | None:
    """Target of the narrowest symbol containing the character `offset` into the
    given occurrence of `needle` (positions in UTF-16 code units, as the editor)."""
    index = -1
    for _ in range(occurrence + 1):
        index = content.index(needle, index + 1)
    index += offset
    line = content.count("\n", 0, index)
    text = content[content.rfind("\n", 0, index) + 1:index]
    character = len(text) + sum(ord(item) > 0xFFFF for item in text)
    found = [
        symbol for symbol in result["symbols"]
        if (symbol[0], symbol[1]) <= (line, character) < (symbol[2], symbol[3])
    ]
    found.sort(key=lambda symbol: (symbol[2] - symbol[0], symbol[3] - symbol[1]))
    return result["targets"][found[0][4]] if found else None


def tree_state(project: Path) -> dict[str, tuple[int, int]]:
    return {
        path.relative_to(project).as_posix(): (path.stat().st_mtime_ns, path.stat().st_size)
        for path in project.rglob("*")
    }


def brief(result: dict) -> list[tuple]:
    return [
        (item["severity"], item["code"], item["range"]["start"]["line"], item["range"]["start"]["character"],
         item["range"]["end"]["line"], item["range"]["end"]["character"])
        for item in result["diagnostics"]
    ]


class LintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.project = copy_demo(Path(cls.temporary.name))

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def lint(self, content: str, path: str = "seeknal/transforms/x.yml") -> dict:
        return studio_lint.lint(self.project, path, content)

    def sql(self, sql: str) -> dict:
        return self.lint(TRANSFORM + "".join(f"  {line}\n" for line in sql.split("\n")))

    def test_clean_demo_files_have_no_diagnostics(self):
        for path in sorted((self.project / "seeknal").rglob("*.yml")):
            relative = path.relative_to(self.project).as_posix()
            with self.subTest(relative):
                self.assertEqual([], self.lint(path.read_text(), relative)["diagnostics"])

    def test_yaml_syntax_error_uses_problem_mark(self):
        result = self.lint("kind: transform\nname: x: y\n")
        self.assertEqual([(1, "yaml-syntax", 1, 7, 1, 8)], brief(result))
        self.assertIn("mapping values are not allowed here", result["diagnostics"][0]["message"])

    def test_missing_kind_and_required_fields(self):
        self.assertEqual([(1, "missing-kind", 0, 0, 0, 7)], brief(self.lint("name: x\n")))
        result = self.lint("kind: feature_group\nname: x\n", "seeknal/feature_groups/x.yml")
        self.assertEqual([(1, "missing-field", 0, 0, 0, 4)], brief(result))
        self.assertIn("entity, materialization", result["diagnostics"][0]["message"])
        unknown = self.lint("kind: transfrom\nname: x\n")
        self.assertEqual([(1, "unknown-kind", 0, 6, 0, 15)], brief(unknown))
        self.assertEqual(["transform"], unknown["diagnostics"][0]["data"]["suggestions"])

    def test_name_must_match_file_name_but_not_for_drafts(self):
        content = (self.project / CLEAN_ORDERS).read_text().replace("name: clean_orders", "name: paid_orders")
        self.assertEqual([(2, "name-mismatch", 1, 6, 1, 17)], brief(self.lint(content, CLEAN_ORDERS)))
        self.assertEqual([], self.lint(content, ".seeknal/drafts/draft_transform_x.yml")["diagnostics"])

    def test_unknown_field_is_a_warning(self):
        result = self.lint("kind: transform\nname: x\ntransfrom: SELECT 1\n")
        self.assertEqual([(2, "unknown-field", 2, 0, 2, 9)], brief(result))
        self.assertEqual("transform", result["diagnostics"][0]["data"]["suggestions"][0])

    def test_sql_typo_in_block_scalar_is_marked_at_the_exact_buffer_position(self):
        content = (self.project / CLEAN_ORDERS).read_text().replace("  SELECT\n", "  SELEC\n", 1)
        self.assertEqual("  SELEC", content.split("\n")[4])
        result = self.lint(content, CLEAN_ORDERS)
        self.assertEqual([(1, "sql-syntax", 4, 2, 4, 7)], brief(result))
        self.assertIn("SELEC", result["diagnostics"][0]["message"])

    def test_sql_rejected_only_by_sqlglot_is_not_an_error(self):
        result = self.sql("SELECT order_id FROM source.orders,")
        self.assertEqual([(3, "sql-unanalysed", 5, 0, 5, 9)], brief(result))
        self.assertEqual([{"code": "tables", "reason": "sqlglot could not parse the SQL"}], result["skipped"])

    def test_sql_rejected_by_duckdb_after_sqlglot_accepts_is_an_error(self):
        self.assertEqual([(1, "sql-syntax", 6, 40, 6, 41)], brief(self.sql("SELECT * FROM source.orders WHERE x = = 1")))

    def test_templates_keep_positions_and_soften_syntax_errors(self):
        self.assertEqual([], self.sql("SELECT * FROM source.orders WHERE ordered_at > '{{ start }}' AND amount = {{ n }}")["diagnostics"])
        self.assertEqual([], self.sql("SELECT * FROM source_{{ env }}")["diagnostics"])
        self.assertEqual(
            [(1, "unknown-table", 6, 48, 6, 60)],
            brief(self.sql("SELECT '{{ a }}' AS x FROM source.orders JOIN source.ordrs USING (x)")),
        )
        self.assertEqual([(2, "sql-syntax", 6, 2, 6, 7)], brief(self.sql("SELEC {{ cols }} FROM source.orders")))

    def test_folded_and_quoted_sql_are_reported_on_the_key_line(self):
        content = "kind: transform\nname: x\ninputs:\n  - ref: source.orders\ntransform: >\n  SELECT * FROM\n  source.ordrs\n"
        result = self.lint(content)
        self.assertEqual([(1, "unknown-table", 4, 0, 4, 9)], brief(result))
        self.assertIn("SQL line 1, column 15", result["diagnostics"][0]["message"])
        quoted = self.lint('kind: transform\nname: x\ntransform: "SELEC 1"\n')
        self.assertEqual([(1, "sql-syntax", 2, 0, 2, 9)], brief(quoted))

    def test_single_line_plain_sql_maps_exactly(self):
        content = "kind: transform\nname: x\ninputs:\n  - ref: source.orders\ntransform: SELECT * FROM source.ordrs\n"
        self.assertEqual([(1, "unknown-table", 4, 25, 4, 37)], brief(self.lint(content)))

    def test_python_syntax_error_position(self):
        result = self.lint("s = 'é'\nprint(s +)\n", "seeknal/pipelines/a.py")
        self.assertEqual([(1, "python-syntax", 1, 9, 1, 10)], brief(result))
        self.assertEqual([], self.lint("x = 1\n", "seeknal/pipelines/a.py")["diagnostics"])

    def test_unknown_input_ref_with_suggestion(self):
        content = TRANSFORM.replace("source.customers", "source.custmers") + "  SELECT * FROM input_0\n"
        result = self.lint(content)
        self.assertEqual([(1, "unknown-node", 4, 9, 4, 24)], brief(result))
        self.assertEqual("source.customers", result["diagnostics"][0]["data"]["suggestions"][0])

    def test_unknown_sql_tables_with_suggestions(self):
        result = self.sql("SELECT * FROM source.ordrs JOIN orders USING (order_id)")
        self.assertEqual(
            [(1, "unknown-table", 6, 16, 6, 28), (1, "unknown-table", 6, 34, 6, 40)], brief(result),
        )
        self.assertEqual("source.orders", result["diagnostics"][0]["data"]["suggestions"][0])
        self.assertIn("Did you mean 'source.orders'?", result["diagnostics"][1]["message"])
        self.assertEqual([(1, "input-out-of-range", 6, 16, 6, 23)], brief(self.sql("SELECT * FROM input_2")))

    def test_ref_calls_must_be_listed_in_inputs(self):
        self.assertEqual([], self.sql("SELECT * FROM ref('source.orders')")["diagnostics"])
        self.assertEqual(
            [(1, "ref-not-in-inputs", 6, 16, 6, 45)], brief(self.sql("SELECT * FROM ref('transform.clean_orders')")),
        )
        unknown = self.sql("SELECT * FROM ref('source.ordrs')")
        self.assertEqual([(1, "unknown-node", 6, 16, 6, 35)], brief(unknown))
        self.assertEqual("source.orders", unknown["diagnostics"][0]["data"]["suggestions"][0])

    def test_existing_node_missing_from_inputs_is_a_warning(self):
        self.assertEqual(
            [(2, "not-in-inputs", 6, 16, 6, 38), (2, "not-in-inputs", 6, 44, 6, 66)],
            brief(self.sql("SELECT * FROM transform.clean_orders JOIN transform_customer_ltv USING (customer_id)")),
        )

    def test_valid_table_forms_are_not_flagged(self):
        cases = [
            "WITH paid AS (SELECT * FROM source.orders) SELECT p.order_id FROM paid AS p",
            "SELECT o.order_id FROM source.orders AS o JOIN source.customers c USING (customer_id)",
            "SELECT * FROM input_0 JOIN input_1 USING (customer_id)",
            "SELECT * FROM source_orders JOIN source_customers USING (customer_id)",
            "SELECT * FROM \"source\".\"orders\"",
            "SELECT * FROM 'data/orders.csv' JOIN read_csv('data/customers.csv') r ON true",
            "SELECT * FROM source.orders, unnest([1, 2]) AS t(x)",
            "SELECT * FROM (VALUES (1)) v(a), range(3)",
            "CREATE TABLE paid AS SELECT * FROM source.orders;\nSELECT * FROM paid",
            # Cases from tests/test_sql_draft_routes.py.
            "WITH input_0 AS (SELECT 99 AS n)\nSELECT 'input_0' AS literal_name, n FROM input_0",
            "SELECT nested.order_id\nFROM (SELECT order_id FROM source.orders) AS input_0\n"
            "JOIN (SELECT 1 AS order_id) AS nested ON nested.order_id = input_0.order_id",
            "SELECT input_0.order_id FROM input_0",
            "SELECT source.orders.order_id FROM source.orders",
            "SELECT orders.order_id FROM source.orders AS orders",
        ]
        for sql in cases:
            with self.subTest(sql):
                self.assertEqual([], self.sql(sql)["diagnostics"])

    def test_python_nodes_are_indexed_without_executing_them(self):
        marker = Path(self.temporary.name) / "imported.marker"
        pipelines = self.project / "seeknal" / "pipelines"
        pipelines.mkdir(exist_ok=True)
        node = pipelines / "enrich.py"
        node.write_text(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('imported')\n"
            "from seeknal.pipeline import transform\n\n"
            "@transform(name='enriched', inputs=['source.orders'])\n"
            "def enrich(ctx):\n    return ctx.ref('source.orders')\n"
        )
        try:
            content = TRANSFORM.replace("source.customers", "transform.enriched") + "  SELECT * FROM input_1\n"
            self.assertEqual([], self.lint(content)["diagnostics"])
            self.assertEqual([], self.lint(node.read_text(), "seeknal/pipelines/enrich.py")["diagnostics"])
            self.assertFalse(marker.exists())
        finally:
            node.unlink()

    def test_alias_bomb_is_bounded(self):
        bomb = "a: &a [x,x,x,x,x,x,x,x,x,x]\n" + "".join(
            f"{name}: &{name} [{', '.join([f'*{previous}'] * 10)}]\n"
            for previous, name in zip("abcdefg", "bcdefgh")
        )
        for tail in ("kind: *h\nname: t\n", "kind: transform\nname: *h\n", "kind: transform\nname: t\ninputs: *h\n"):
            with self.subTest(tail):
                started = time.perf_counter()
                result = self.lint(bomb + tail)
                self.assertLess(time.perf_counter() - started, 2)
                self.assertEqual(["yaml-too-large"], [item["code"] for item in result["diagnostics"]])
        # A bomb in another project file is indexed without expanding it.
        bad = self.project / "seeknal" / "sources" / "bomb.yml"
        bad.write_text(bomb + "kind: *h\nname: *h\n")
        try:
            started = time.perf_counter()
            self.assertEqual([], self.sql("SELECT * FROM source.orders")["diagnostics"])
            self.assertLess(time.perf_counter() - started, 2)
        finally:
            bad.unlink()

    def test_recursive_aliases_are_reported_quickly(self):
        for content in (
            "kind: transform\nname: t\nx: &a [*a]\n",
            "kind: transform\nname: t\nx: &a {k: *a}\n",
            "&r {kind: transform, name: t, self: *r}\n",
            "kind: transform\nname: t\nx: &a [&b [*a]]\ny: *b\n",
            "kind: transform\nname: t\nx: &a {k: &b {j: [*a, *b]}}\n",
        ):
            with self.subTest(content):
                started = time.perf_counter()
                result = self.lint(content)
                self.assertLess(time.perf_counter() - started, 0.5)
                self.assertEqual(["yaml-too-large"], [item["code"] for item in result["diagnostics"]])
                self.assertIn("recursive alias", result["diagnostics"][0]["message"])
        shared = self.lint("kind: transform\nname: x\ndescription: &a [1]\ntags: [*a, *a]\n")
        self.assertEqual([], shared["diagnostics"])  # shared, non-recursive aliases are fine
        recursive = self.project / "seeknal" / "sources" / "recursive.yml"
        recursive.write_text("kind: &k [*k]\nname: &n {self: *n}\n")
        try:
            started = time.perf_counter()
            self.assertEqual([], self.sql("SELECT * FROM source.orders")["diagnostics"])
            self.assertLess(time.perf_counter() - started, 1)
        finally:
            recursive.unlink()

    def test_long_brace_runs_lint_in_linear_time(self):
        for sql in ("{" * 300_000, "{{" + "{" * 300_000 + "}x"):
            started = time.perf_counter()
            self.lint(TRANSFORM + "  SELECT 1 -- " + sql + "\n")
            self.assertLess(time.perf_counter() - started, 1)
        # Same matches as Seeknal's ParameterResolver.PARAM_PATTERN.
        seeknal_pattern = re.compile(r"\{\{\s*([^}]+)\s*\}\}")
        for text in ("{{ a }}x {{{ b\n c }}", "{{}}{{ a }}", "{{ a } b }} {{ }", "{{{{x}}}}", "{ {{a}} }}", "{{a}"):
            with self.subTest(text):
                expected = [match.span() for match in seeknal_pattern.finditer(text)]
                self.assertEqual(expected, studio_lint.template_spans(text))

    def test_feature_group_sql_reads_the_source_view(self):
        feature_group = (
            "kind: feature_group\nname: x\nentity: customer\nmaterialization: {}\n"
            "inputs:\n  - ref: transform.clean_orders\ntransform: |\n"
        )
        result = studio_lint.lint(self.project, "seeknal/feature_groups/x.yml", feature_group + "  SELECT * FROM source\n")
        self.assertEqual([], result["diagnostics"])
        self.assertEqual([{"code": "tables", "reason": "table names in feature_group SQL depend on the run"}], result["skipped"])
        for sql in ("SELECT * FROM input_0", "SELECT * FROM __THIS__", "SELECT * FROM transform.clean_orders"):
            with self.subTest(sql):
                self.assertEqual([], studio_lint.lint(self.project, "seeknal/feature_groups/x.yml", feature_group + f"  {sql}\n")["diagnostics"])
        ref = studio_lint.lint(self.project, "seeknal/feature_groups/x.yml", feature_group + "  SELECT * FROM ref('transform.clean_orders')\n")
        self.assertEqual([(1, "ref-not-resolved", 7, 16, 7, 45)], brief(ref))
        typo = studio_lint.lint(self.project, "seeknal/feature_groups/x.yml", feature_group + "  SELEC * FROM source\n")
        self.assertEqual([(1, "sql-syntax", 7, 2, 7, 7)], brief(typo))

    def test_messages_and_diagnostic_counts_are_capped(self):
        long_name = "t" * 5000
        result = self.lint(f"kind: {long_name}\nname: x\n")
        self.assertLessEqual(len(result["diagnostics"][0]["message"]), studio_lint.MESSAGE_LIMIT)
        result = self.sql(f"SELECT * FROM {long_name}")
        self.assertLessEqual(len(result["diagnostics"][0]["message"]), studio_lint.MESSAGE_LIMIT)
        many = self.sql("SELECT * FROM " + ", ".join(f"missing_{index}" for index in range(300)))
        self.assertEqual(studio_lint.MAX_DIAGNOSTICS, len(many["diagnostics"]))

    def test_malformed_index_file_is_skipped_and_downgrades_unknowns(self):
        bad = self.project / "seeknal" / "sources" / "bad.yml"
        bad.write_text("kind: [source]\nname: bad\n")
        try:
            result = self.sql("SELECT * FROM source.orders JOIN source.missing USING (x)")
            self.assertEqual([(2, "unknown-table", 6, 35, 6, 49)], brief(result))
        finally:
            bad.unlink()

    def test_index_byte_budget_marks_index_incomplete(self):
        original = studio_lint.INDEX_BYTES_LIMIT
        studio_lint.INDEX_BYTES_LIMIT = 10
        try:
            self.assertEqual(
                [(2, "unknown-node", 3, 9, 3, 22), (2, "unknown-node", 4, 9, 4, 25), (2, "unknown-table", 6, 16, 6, 29)],
                brief(self.sql("SELECT * FROM source.orders")),
            )
        finally:
            studio_lint.INDEX_BYTES_LIMIT = original

    def test_only_yml_files_are_discovered(self):
        extra = self.project / "seeknal" / "sources" / "extra.yaml"
        extra.write_text("kind: source\nname: extra\n")
        try:
            self.assertEqual("unknown-table", self.sql("SELECT * FROM source.extra")["diagnostics"][0]["code"])
            result = self.lint(extra.read_text(), "seeknal/sources/extra.yaml")
            self.assertEqual([(3, "not-discovered", 0, 0, 0, 12)], brief(result))
            self.assertEqual([], self.lint(extra.read_text(), ".seeknal/drafts/extra.yaml")["diagnostics"])
        finally:
            extra.unlink()

    def test_internal_editor_snapshot_paths_are_drafts(self):
        content = (self.project / CLEAN_ORDERS).read_text()
        self.assertEqual([], self.lint(content, ".seeknal/drafts/.editor-0123abcd.yml")["diagnostics"])

    def test_mapping_inputs_follow_the_executor(self):
        mapping = "kind: transform\nname: x\ninputs:\n  o: ref:source.orders\ntransform: "
        note = (2, "inputs-mapping", 2, 0, 2, 6)
        self.assertEqual([note], brief(self.lint(mapping + "SELECT * FROM $o\n")))
        self.assertEqual([note], brief(self.lint(mapping + "SELECT * FROM {{o}}\n")))
        self.assertEqual([note, (1, "input-out-of-range", 4, 25, 4, 32)], brief(self.lint(mapping + "SELECT * FROM input_0\n")))
        self.assertEqual(
            [note, (1, "ref-not-resolved", 4, 25, 4, 45)],
            brief(self.lint(mapping + "SELECT * FROM ref('source.orders')\n")),
        )
        self.assertEqual([note, (1, "unknown-node", 3, 5, 3, 21)], brief(self.lint(mapping.replace("orders", "ordrs") + "SELECT 1\n")))

    def test_list_input_ref_prefix_is_matched_verbatim_by_ref_calls(self):
        string_item = "kind: transform\nname: x\ninputs:\n  - ref:source.orders\ntransform: "
        prefixed = self.lint(string_item + "SELECT * FROM ref('source.orders')\n")
        self.assertEqual([(1, "ref-not-in-inputs", 4, 25, 4, 45)], brief(prefixed))
        self.assertIn("listed as 'ref:source.orders'; write it as 'source.orders'", prefixed["diagnostics"][0]["message"])
        self.assertEqual([], self.lint(string_item + "SELECT * FROM ref('ref:source.orders')\n")["diagnostics"])
        self.assertEqual([], self.lint(string_item + "SELECT * FROM input_0\n")["diagnostics"])

    def test_this_exists_only_for_exactly_one_list_input(self):
        single = "kind: transform\nname: x\ninputs:\n  - ref: source.orders\ntransform: SELECT * FROM __THIS__\n"
        self.assertEqual([], self.lint(single)["diagnostics"])
        result = self.sql("SELECT * FROM __THIS__")
        self.assertEqual([(1, "this-unavailable", 6, 16, 6, 24)], brief(result))
        self.assertIn("exactly one input (it has 2)", result["diagnostics"][0]["message"])
        none = self.lint("kind: transform\nname: x\ntransform: SELECT * FROM __THIS__\n")
        self.assertIn("(it has 0)", none["diagnostics"][0]["message"])
        mapping = self.lint("kind: transform\nname: x\ninputs:\n  o: ref:source.orders\ntransform: SELECT * FROM __THIS__\n")
        self.assertEqual(["inputs-mapping", "this-unavailable"], [item["code"] for item in mapping["diagnostics"]])
        self.assertIn("not created when inputs is a mapping", mapping["diagnostics"][1]["message"])

    def test_positions_with_tabs_accents_and_emoji(self):
        self.assertEqual([(1, "sql-syntax", 6, 18, 6, 25)], brief(self.sql("SELECT\t'a'\tFORM input_0")))
        self.assertEqual([(1, "sql-syntax", 6, 22, 6, 26)], brief(self.sql("SELECT 'héllo' AS a FORM input_0")))
        # Characters are UTF-16 code units: the emoji counts as two.
        self.assertEqual([(1, "sql-syntax", 6, 24, 6, 28)], brief(self.sql("SELECT 'héllo😀' AS a FORM input_0")))
        self.assertEqual(
            [(1, "unknown-table", 6, 24, 6, 36)], brief(self.sql("SELECT '😀' AS a FROM source.ordrs")),
        )
        python = self.lint("print('😀' +)\n", "seeknal/pipelines/a.py")
        self.assertEqual([(1, "python-syntax", 0, 12, 0, 13)], brief(python))

    def test_multiline_templates_are_masked(self):
        result = self.sql("SELECT * FROM input_0 WHERE ordered_at > {{\n start }} AND amount IN (SELECT 1 FROM nope)")
        line = " start }} AND amount IN (SELECT 1 FROM nope)"
        start = 2 + line.index("nope")
        self.assertEqual([(1, "unknown-table", 7, start, 7, start + 4)], brief(result))

    def test_deep_nesting_reports_info_instead_of_failing(self):
        for content in (
            TRANSFORM + "  SELECT " + "(" * 3000 + "1" + ")" * 3000 + "\n",
            "a: " + "[" * 5000 + "]" * 5000 + "\n",
        ):
            result = self.lint(content)
            self.assertEqual([(3, "unanalysed", 0, 0, 0, len(content.split("\n")[0]))], brief(result))

    def test_duckdb_parse_session_has_no_external_access(self):
        import duckdb

        connection = duckdb.connect(":memory:", config=studio_lint.DUCKDB_CONFIG)
        try:
            settings = connection.execute(
                "SELECT current_setting('enable_external_access'), current_setting('autoload_known_extensions'),"
                " current_setting('autoinstall_known_extensions')"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual((False, False, False), settings)

    def test_seeknal_schema_copy_matches_installed_sdk(self):
        try:
            from seeknal.workflow.dag import DAGBuilder
            from seeknal.workflow.validators import SCHEMAS
        except ImportError as error:
            self.skipTest(f"Seeknal SDK unavailable: {error}")
        self.assertEqual(SCHEMAS, studio_lint.SCHEMAS)
        self.assertEqual(set(DAGBuilder.KIND_MAP), set(studio_lint.SCHEMAS))


class ColumnTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.project = copy_demo(Path(cls.temporary.name))
        seeknal = cls.project / "seeknal"
        files = {
            "transforms/all_orders.yml": "kind: transform\nname: all_orders\ninputs:\n  - ref: source.orders\n"
                                         "transform: SELECT * EXCLUDE (status) FROM source.orders\n",
            "transforms/all_again.yml": "kind: transform\nname: all_again\ninputs:\n  - ref: transform.all_orders\n"
                                        "transform: SELECT * FROM transform.all_orders\n",
            "transforms/loop_a.yml": "kind: transform\nname: loop_a\ninputs:\n  - ref: transform.loop_b\n"
                                     "transform: SELECT * FROM transform.loop_b\n",
            "transforms/loop_b.yml": "kind: transform\nname: loop_b\ninputs:\n  - ref: transform.loop_a\n"
                                     "transform: SELECT * FROM transform.loop_a\n",
            "sources/raw.yml": "kind: source\nname: raw\nsource: csv\ntable: data/raw.csv\n",
            "sources/logged.yml": "kind: source\nname: logged\nsource: csv\ntable: data/logged.csv\n",
            "sources/partial.yml": "kind: source\nname: partial\nsource: csv\ntable: data/p.csv\n"
                                   "columns:\n  id: {dtype: string}\n",
            "sources/linked.yml": "kind: source\nname: linked\nsource: csv\ntable: data/l.csv\n",
            "sources/folder.yml": "kind: source\nname: folder\nsource: csv\ntable: data/f.csv\n",
            "sources/junk.yml": "kind: source\nname: junk\nsource: csv\ntable: data/j.csv\n",
            "pipelines/enrich.py": "from seeknal.pipeline import source\n\n"
                                   "@source(name='typed', columns={'id': 'string', 'score': 'double'})\n"
                                   "def typed(ctx):\n    return None\n",
        }
        for relative, content in files.items():
            (seeknal / relative).parent.mkdir(parents=True, exist_ok=True)
            (seeknal / relative).write_text(content)
        import pyarrow as arrow
        import pyarrow.parquet as parquet

        output = cls.project / "target" / "intermediate"
        output.mkdir(parents=True)
        parquet.write_table(arrow.table({"event_id": [1], "event_at": ["2026-01-01"]}), output / "source_logged.parquet")
        # Declared columns list only `id`; the last run proves `id` and `extra` exist.
        parquet.write_table(arrow.table({"id": ["a"], "extra": [1]}), output / "source_partial.parquet")
        outside = Path(cls.temporary.name) / "outside.parquet"
        parquet.write_table(arrow.table({"secret": [1]}), outside)
        (output / "source_linked.parquet").symlink_to(outside)
        (output / "source_folder.parquet").mkdir()
        with open(output / "source_junk.parquet", "wb") as junk:
            junk.seek(50_000_000)
            junk.write(b"not parquet")

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def sql(self, sql: str, inputs: tuple[str, ...] = ("source.orders", "source.customers")) -> dict:
        header = "kind: transform\nname: x\ninputs:\n" + "".join(f"  - ref: {ref}\n" for ref in inputs)
        content = header + "transform: |\n" + "".join(f"  {line}\n" for line in sql.split("\n"))
        return studio_lint.lint(self.project, "seeknal/transforms/x.yml", content)

    def line(self, result: dict) -> list[tuple]:
        """(severity, code, character, end, origin, first suggestion) on the first SQL line."""
        return [
            (item["severity"], item["code"], item["range"]["start"]["character"], item["range"]["end"]["character"],
             item.get("data", {}).get("schema_origin"), (item.get("data", {}).get("suggestions") or [None])[0])
            for item in result["diagnostics"]
        ]

    def test_declared_columns_only_give_warnings(self):
        # Seeknal does not project sources to their declared columns, so a miss
        # against declared-only columns is a warning, never an error.
        result = self.sql("SELECT o.amout, segmnt FROM source.orders o JOIN source.customers c USING (customer_id)")
        self.assertEqual(
            [(2, "unknown-column", 11, 16, "declared", "amount"), (2, "unknown-column", 18, 24, "declared", "segment")],
            self.line(result),
        )
        self.assertEqual(
            "Column 'amout' is not in the declared columns of source.orders. Did you mean 'amount'?",
            result["diagnostics"][0]["message"],
        )
        self.assertEqual(
            "Column 'segmnt' not found in source.orders or source.customers. Did you mean 'segment'? "
            "(declared columns may be incomplete)",
            result["diagnostics"][1]["message"],
        )

    def test_inferred_columns_and_star_propagation_through_two_transforms(self):
        # SELECT * over a declared-only source inherits its uncertainty: warnings.
        result = self.sql("SELECT a.amount, a.amout, a.status FROM transform.all_again a", ("transform.all_again",))
        self.assertEqual(
            [(2, "unknown-column", 21, 26, "inferred", "amount"), (2, "unknown-column", 30, 36, "inferred", None)],
            self.line(result),
        )
        self.assertIn("inferred from declared columns, which may be incomplete", result["diagnostics"][0]["message"])
        # Explicit select lists are complete: errors.
        ltv = self.sql("SELECT l.segmnt FROM transform.customer_ltv l", ("transform.customer_ltv",))
        self.assertEqual([(1, "unknown-column", 11, 17, "inferred", "segment")], self.line(ltv))
        self.assertEqual(
            "Column 'segmnt' not found in transform.customer_ltv. Did you mean 'segment'?", ltv["diagnostics"][0]["message"],
        )

    def test_select_aliases_ctes_and_duckdb_forms_are_not_flagged(self):
        cases = [
            "SELECT amount * 2 AS doubled, doubled + 1 AS more FROM source.orders\n"
            "WHERE doubled > 1 GROUP BY doubled HAVING doubled > 0 ORDER BY more",
            "WITH paid AS (SELECT order_id AS id, amount FROM source.orders) SELECT id, paid.amount FROM paid",
            "WITH paid(i, a) AS (SELECT order_id, amount FROM source.orders) SELECT i, a FROM paid",
            "SELECT * EXCLUDE (status) REPLACE (amount * 2 AS amount) FROM source.orders",
            "SELECT {'a': amount}.a AS s, s.a, list_transform([amount], z -> z + 1) AS l FROM source.orders",
            "SELECT COLUMNS('am.*'), struct_pack(k := amount), rowid FROM source.orders",
            "SELECT status, count(*) AS n FROM source.orders GROUP BY ALL ORDER BY ALL",
            "SELECT o.order_id FROM source.orders o WHERE EXISTS (\n"
            "SELECT 1 FROM source.customers c WHERE c.customer_id = o.customer_id AND segment <> status)",
            "SELECT d.total FROM (SELECT customer_id, sum(amount) AS total FROM source.orders GROUP BY ALL) d",
            "SELECT * FROM source.orders o, (SELECT o.amount + 1 AS bumped) t",
            "SELECT order_id FROM source.orders QUALIFY row_number() OVER (PARTITION BY customer_id ORDER BY amount) = 1",
            'SELECT "AMOUNT", O.Order_Id FROM source.orders o',
            "SELECT anything FROM read_csv('data/x.csv')",
            "CREATE TABLE t AS SELECT * FROM source.orders;\nSELECT whatever FROM t",
            "SELECT input_0.amount, input_1.segment FROM input_0 JOIN input_1 USING (customer_id)",
            "SELECT order_id FROM source.orders UNION ALL SELECT customer_id FROM source.customers",
        ]
        for sql in cases:
            with self.subTest(sql):
                self.assertEqual([], self.sql(sql)["diagnostics"])

    def test_cte_and_derived_table_outputs_are_checked(self):
        self.assertEqual(
            [(1, "unknown-column", 78, 84, "inferred", "amount")],
            self.line(self.sql("WITH paid AS (SELECT order_id AS id, amount FROM source.orders) SELECT paid.amonut FROM paid")),
        )
        renamed = self.sql("WITH paid(i, a) AS (SELECT order_id, amount FROM source.orders) SELECT paid.amount FROM paid")
        self.assertEqual("unknown-column", renamed["diagnostics"][0]["code"])

    def test_quoted_identifiers_and_placeholders_resolve_to_their_node(self):
        self.assertEqual([(2, "unknown-column", 11, 18, "declared", "amount")], self.line(self.sql('SELECT o."amout" FROM source.orders o')))
        self.assertEqual([(2, "unknown-column", 11, 16, "declared", "amount")], self.line(self.sql("SELECT r.amout FROM ref('source.orders') r")))
        self.assertEqual([(2, "unknown-column", 17, 22, "declared", "amount")], self.line(self.sql("SELECT input_0.amout FROM input_0")))
        self.assertEqual([(2, "unknown-column", 9, 14, "declared", "amount")], self.line(self.sql("SELECT amout FROM __THIS__", ("source.orders",))))
        mapping = "kind: transform\nname: x\ninputs:\n  o: ref:source.orders\ntransform: SELECT t.amout FROM $o t\n"
        result = studio_lint.lint(self.project, "seeknal/transforms/x.yml", mapping)
        self.assertEqual(["inputs-mapping", "unknown-column"], [item["code"] for item in result["diagnostics"]])
        self.assertEqual("amount", result["diagnostics"][1]["data"]["suggestions"][0])

    def test_unknown_upstream_columns_only_produce_one_info(self):
        result = self.sql("SELECT r.anything, r.other, nothing FROM source.raw r", ("source.raw",))
        self.assertEqual([(3, "columns-unknown", 43, 53, None, None)], self.line(result))
        self.assertIn("Columns of source.raw are unknown", result["diagnostics"][0]["message"])
        cycle = self.sql("SELECT l.whatever FROM transform.loop_a l", ("transform.loop_a",))
        self.assertEqual(["columns-unknown"], [item["code"] for item in cycle["diagnostics"]])

    def test_last_run_parquet_schema_gives_warnings(self):
        result = self.sql("SELECT l.event_id, l.event_ts FROM source.logged l", ("source.logged",))
        self.assertEqual([(2, "unknown-column", 23, 31, "last_run", "event_at")], self.line(result))
        self.assertTrue(result["diagnostics"][0]["message"].endswith("(from last run)"))

    def test_last_run_schema_wins_over_declared_columns(self):
        result = self.sql("SELECT p.id, p.extra, p.nope FROM source.partial p", ("source.partial",))
        self.assertEqual([(2, "unknown-column", 26, 30, "last_run", None)], self.line(result))
        self.assertIn("(from last run)", result["diagnostics"][0]["message"])

    def test_parquet_footer_reader_matches_pyarrow(self):
        import pyarrow as arrow
        import pyarrow.parquet as parquet

        tables = {
            "flat": arrow.table({"a": [1], "b": ["x"], "c": [1.5], "d": [True]}),
            "nested": arrow.table({
                "id": [1], "s": [{"x": 1, "y": {"z": "q"}}], "l": [[1, 2]],
                "m": arrow.array([[("k", 1)]], type=arrow.map_(arrow.string(), arrow.int64())), "after": [2],
            }),
            "unicode": arrow.table({"héllo😀": [1], "Mixed Case": [2]}),
            "wide": arrow.table({f"c{index}": [index] for index in range(300)}),
        }
        folder = Path(self.temporary.name) / "footers"
        folder.mkdir(exist_ok=True)
        for name, table in tables.items():
            for compression in ("snappy", "none"):
                with self.subTest(name=name, compression=compression):
                    path = folder / f"{name}-{compression}.parquet"
                    parquet.write_table(table, path, compression=compression)
                    self.assertEqual(parquet.read_schema(path).names, studio_lint.parquet_columns(path))

    def test_hostile_parquet_footers_terminate_quickly(self):
        import struct

        def varint(value: int) -> bytes:
            out = b""
            while True:
                low, value = value & 0x7F, value >> 7
                if not value:
                    return out + bytes([low])
                out += bytes([low | 0x80])

        def wrap(footer: bytes) -> bytes:
            return b"PAR1" + footer + struct.pack("<I", len(footer)) + b"PAR1"

        folder = Path(self.temporary.name) / "hostile"
        folder.mkdir(exist_ok=True)
        cases = {
            "map-of-booleans": wrap(b"\x1b" + varint(2 ** 60) + b"\x11\x00"),
            "empty-structs-16mb": wrap(b"\x29\xfc" + varint(2 ** 40) + b"\x00" * 15_900_000),
            "huge-list": wrap(b"\x29\xfc" + varint(2 ** 60) + b"\x00" * 1000),
            "deep-nesting": wrap(b"\x1c" * 100_000 + b"\x00" * 100_000),
            "huge-binary": wrap(b"\x29\x1c\x48" + varint(2 ** 62) + b"x\x00"),
            "length-past-file": b"PAR1\x00\x00\x00\x00" + struct.pack("<I", 0xFFFFFFFF) + b"PAR1",
        }
        for name, data in cases.items():
            with self.subTest(name):
                path = folder / f"{name}.parquet"
                path.write_bytes(data)
                started = time.perf_counter()
                self.assertIsNone(studio_lint.parquet_columns(path))
                self.assertLess(time.perf_counter() - started, 1)
        fifo = folder / "fifo.parquet"
        os.mkfifo(fifo)
        started = time.perf_counter()
        self.assertIsNone(studio_lint.parquet_columns(fifo))
        self.assertLess(time.perf_counter() - started, 1)

    def test_unusable_parquet_files_mean_unknown_columns(self):
        for name in ("linked", "folder", "junk"):
            with self.subTest(name):
                started = time.perf_counter()
                result = self.sql(f"SELECT x.anything, x.secret FROM source.{name} x", (f"source.{name}",))
                self.assertLess(time.perf_counter() - started, 1)
                self.assertEqual(["columns-unknown"], [item["code"] for item in result["diagnostics"]])

    def test_last_run_read_never_follows_a_linked_parent_directory(self):
        import pyarrow as arrow
        import pyarrow.parquet as parquet

        base = Path(self.temporary.name) / "linked-parent"
        project, outside = base / "project", base / "outside"
        (project / "target").mkdir(parents=True)
        outside.mkdir()
        parquet.write_table(arrow.table({"secret": [1]}), outside / "source_x.parquet")
        # target/intermediate is a link to a folder outside the project.
        (project / "target" / "intermediate").symlink_to(outside, target_is_directory=True)
        self.assertEqual(["secret"], studio_lint.parquet_columns(outside / "source_x.parquet"))
        self.assertIsNone(studio_lint.last_run_columns(project, "source.x"))
        (project / "target" / "intermediate").unlink()
        (project / "target" / "intermediate").mkdir()
        parquet.write_table(arrow.table({"inside": [1]}), project / "target" / "intermediate" / "source_x.parquet")
        self.assertEqual(["inside"], studio_lint.last_run_columns(project, "source.x"))
        for node in ("...x", "..x", "./x", "source/x.y", ".x"):
            with self.subTest(node=node):
                self.assertIsNone(studio_lint.last_run_columns(project, node))

    def test_set_operations_star_modifiers_and_bound_names(self):
        cases = [
            "SELECT name FROM (SELECT order_id FROM source.orders UNION BY NAME SELECT order_id, segment AS name FROM source.customers)",
            "WITH u AS (SELECT order_id FROM source.orders UNION ALL BY NAME SELECT segment FROM source.customers)\n"
            "SELECT u.segment, u.order_id FROM u",
            "SELECT renamed FROM (SELECT * RENAME (amount AS renamed) FROM source.orders)",
            "SELECT [x + 1 FOR x IN [amount] IF x > 0] AS y FROM source.orders",
            "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n, r.n FROM r",
            "SELECT amount.x FROM source.orders AS amount",
            "SELECT * FROM source.orders o, (SELECT o.amount AS a) WHERE a > 1",
        ]
        for sql in cases:
            with self.subTest(sql):
                self.assertEqual([], self.sql(sql)["diagnostics"])
        renamed = self.sql("SELECT amount FROM (SELECT * RENAME (amount AS renamed) FROM source.orders)")
        self.assertEqual([(2, "unknown-column", 9, 15, "inferred", None)], self.line(renamed))
        recursive = self.sql("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT m FROM r")
        self.assertEqual([(1, "unknown-column", 85, 86, "inferred", None)], self.line(recursive))

    def test_unaliased_subquery_is_named_in_messages(self):
        result = self.sql("SELECT nope FROM (SELECT order_id AS id FROM source.orders)")
        self.assertEqual("Column 'nope' not found in the subquery", result["diagnostics"][0]["message"])

    def test_python_nodes_use_literal_decorator_columns(self):
        result = self.sql("SELECT t.score, t.scroe FROM source.typed t", ("source.typed",))
        self.assertEqual([(2, "unknown-column", 20, 25, "declared", "score")], self.line(result))

    def test_feature_group_sql_has_no_column_checks(self):
        content = (
            "kind: feature_group\nname: x\nentity: customer\nmaterialization: {}\n"
            "inputs:\n  - ref: source.orders\ntransform: SELECT nothing FROM source\n"
        )
        self.assertEqual([], studio_lint.lint(self.project, "seeknal/feature_groups/x.yml", content)["diagnostics"])

    def test_column_positions_are_utf16(self):
        result = self.sql("SELECT '😀' AS e, o.amout FROM source.orders o")
        self.assertEqual([(2, "unknown-column", 22, 27, "declared", "amount")], self.line(result))


class SymbolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.project = copy_demo(Path(cls.temporary.name))
        seeknal = cls.project / "seeknal"
        (seeknal / "sources" / "scored.yml").write_text(
            "kind: source\nname: scored\nsource: csv\ntable: data/s.csv\n"
            "columns:\n  id: {dtype: integer}\n  score: {dtype: float64}\n"
        )
        (seeknal / "sources" / "logged.yml").write_text("kind: source\nname: logged\nsource: csv\ntable: data/l.csv\n")
        (seeknal / "sources" / "partial.yml").write_text(
            "kind: source\nname: partial\nsource: csv\ntable: data/p.csv\ncolumns:\n  id: {dtype: string}\n"
        )
        import pyarrow as arrow
        import pyarrow.parquet as parquet

        output = cls.project / "target" / "intermediate"
        output.mkdir(parents=True)
        parquet.write_table(arrow.table({"event_id": [1], "event_at": ["2026-01-01"]}), output / "source_logged.parquet")
        parquet.write_table(arrow.table({"id": ["a"], "extra": [1]}), output / "source_partial.parquet")

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def sql(self, sql: str, inputs: tuple[str, ...] = ("source.orders", "source.customers")) -> tuple[dict, str]:
        header = "kind: transform\nname: x\ninputs:\n" + "".join(f"  - ref: {ref}\n" for ref in inputs)
        content = header + "transform: |\n" + "".join(f"  {line}\n" for line in sql.split("\n"))
        return studio_lint.lint(self.project, "seeknal/transforms/x.yml", content), content

    def test_each_table_form_ctes_and_aliases(self):
        result, content = self.sql(
            "WITH paid AS (SELECT order_id, amount FROM source.orders)\n"
            "SELECT p.amount FROM paid AS p JOIN source_customers c ON true JOIN input_0 ON true "
            "JOIN ref('source.orders') r ON true"
        )
        self.assertEqual([], result["diagnostics"])
        orders = {"kind": "node", "name": "source.orders", "file": "seeknal/sources/orders.yml", "columns": 5, "origin": "declared"}
        self.assertEqual(orders, hover(result, content, "source.orders", 0))  # inputs entry
        self.assertEqual(orders, hover(result, content, "source.orders", 2))  # schema.name in SQL
        self.assertEqual(orders, hover(result, content, "ref('source.orders')", 0, 2))
        self.assertEqual("source.customers", hover(result, content, "source_customers")["name"])
        self.assertEqual(
            {"kind": "input", "name": "input_0", "node": "source.orders", "file": "seeknal/sources/orders.yml",
             "range": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 22}}},
            hover(result, content, "input_0"),
        )
        paid = {"kind": "cte", "name": "paid", "columns": 2,
                "range": {"start": {"line": 6, "character": 7}, "end": {"line": 6, "character": 11}}}
        self.assertEqual(paid, hover(result, content, "paid", 0))
        self.assertEqual(paid, hover(result, content, "paid", 1))
        alias = {"kind": "alias", "name": "p", "of": "paid",
                 "range": {"start": {"line": 7, "character": 31}, "end": {"line": 7, "character": 32}}}
        self.assertEqual(alias, hover(result, content, "p.amount"))
        self.assertEqual(alias, hover(result, content, "AS p", 0, 3))
        self.assertEqual("source.customers", hover(result, content, " c ON", 0, 1)["of"])
        self.assertEqual("source.orders", hover(result, content, " r ON", 0, 1)["of"])
        self.assertEqual(
            {"kind": "column", "name": "amount", "owner": "p", "origin": "inferred", "type": "integer"},
            hover(result, content, "p.amount", 0, 2),
        )
        this, content = self.sql("SELECT amount FROM __THIS__", ("source.orders",))
        self.assertEqual(
            {"kind": "input", "name": "__THIS__", "node": "source.orders", "file": "seeknal/sources/orders.yml",
             "range": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 22}}},
            hover(this, content, "__THIS__"),
        )
        self.assertEqual("source.orders", hover(this, content, "amount")["owner"])
        mapping = "kind: transform\nname: x\ninputs:\n  o: ref:source.orders\ntransform: SELECT t.amount FROM $o t\n"
        result = studio_lint.lint(self.project, "seeknal/transforms/x.yml", mapping)
        self.assertEqual(
            {"kind": "input", "name": "$o", "node": "source.orders", "file": "seeknal/sources/orders.yml",
             "range": {"start": {"line": 3, "character": 2}, "end": {"line": 3, "character": 3}}},
            hover(result, mapping, "$o"),
        )
        self.assertEqual("source.orders", hover(result, mapping, "t.amount", 0, 2)["owner"])

    def test_column_owners(self):
        result, content = self.sql("SELECT o.amount, segment, customer_id FROM source.orders o JOIN source.customers c USING (customer_id)")
        self.assertEqual(
            {"kind": "column", "name": "amount", "owner": "source.orders", "origin": "declared", "type": "integer"},
            hover(result, content, "amount"),
        )
        self.assertEqual("source.customers", hover(result, content, "segment")["owner"])
        self.assertEqual(
            {"kind": "column", "name": "customer_id", "owner": "source.orders", "origin": "declared", "type": "string",
             "also": ["source.customers"]},
            hover(result, content, "customer_id"),
        )
        natural, content = self.sql("SELECT customer_id FROM source.customers NATURAL JOIN source.orders")
        self.assertEqual(("source.customers", ["source.orders"]), (hover(natural, content, "customer_id")["owner"], hover(natural, content, "customer_id")["also"]))
        # USING merges only the tables of that join; another table having the name makes it ambiguous.
        chained, content = self.sql(
            "SELECT customer_id FROM source.orders o LEFT JOIN source.customers c USING (customer_id) "
            "JOIN source.customers c2 ON true"
        )
        self.assertEqual(
            ["source.orders", "source.customers (c)", "source.customers (c2)"], hover(chained, content, "customer_id")["candidates"],
        )
        # USING with several earlier tables having the name is rejected by DuckDB: ambiguous.
        several, content = self.sql(
            "SELECT customer_id FROM source.orders o JOIN source.customers c ON true "
            "JOIN source.customers c2 USING (customer_id)"
        )
        self.assertEqual("ambiguous", hover(several, content, "customer_id")["origin"])
        both, content = self.sql(
            "SELECT customer_id FROM source.orders o JOIN source.customers c USING (customer_id) "
            "JOIN source.customers c2 USING (customer_id)"
        )
        self.assertEqual(["source.customers (c)", "source.customers (c2)"], hover(both, content, "customer_id")["also"])
        # A single match is not certain while another table's columns are unknown.
        for sql in ("SELECT amount FROM source.orders o JOIN source.raw r ON true",
                    "SELECT amount FROM source.orders o, LATERAL (SELECT * FROM read_csv('x.csv')) l"):
            with self.subTest(sql):
                result, content = self.sql(sql, ("source.orders", "source.raw"))
                target = hover(result, content, "amount")
                self.assertEqual(("unresolved", "source.orders"), (target["origin"], target["candidates"][0]))
                self.assertEqual(1, len(target["unknown"]))
                self.assertNotIn("owner", target)
        unknown, content = self.sql("SELECT foo FROM source.raw r, source.orders o", ("source.raw", "source.orders"))
        self.assertEqual(
            {"kind": "column", "name": "foo", "origin": "unresolved", "candidates": ["r"], "unknown": ["r"]},
            hover(unknown, content, "foo"),
        )
        ambiguous, content = self.sql("SELECT customer_id FROM source.orders o JOIN source.customers c ON o.customer_id = c.customer_id")
        self.assertEqual(
            {"kind": "column", "name": "customer_id", "origin": "ambiguous", "candidates": ["source.orders", "source.customers"]},
            hover(ambiguous, content, "customer_id"),
        )
        missing, content = self.sql("SELECT nope FROM source.orders")
        self.assertEqual(["unknown-column"], [item["code"] for item in missing["diagnostics"]])
        self.assertEqual(
            {"kind": "column", "name": "nope", "origin": "unresolved", "candidates": ["source.orders"]},
            hover(missing, content, "nope"),
        )
        reused, content = self.sql("SELECT amount * 2 AS doubled FROM source.orders WHERE doubled > 1")
        doubled = {"kind": "column", "name": "doubled", "owner": "transform.x", "origin": "inferred", "type": "INT",
                   "range": {"start": {"line": 6, "character": 23}, "end": {"line": 6, "character": 30}}}
        self.assertEqual(doubled, hover(reused, content, "doubled", 0))
        self.assertEqual(doubled, hover(reused, content, "doubled", 1))
        # DuckDB also resolves an outer select alias inside a subquery, after table columns.
        for sql in ("SELECT amount AS z, (SELECT z FROM source.customers) AS inner_z FROM source.orders",
                    "SELECT amount AS z FROM source.orders WHERE z IN (SELECT z FROM source.customers)"):
            with self.subTest(sql):
                outer, content = self.sql(sql)
                self.assertEqual([], outer["diagnostics"])
                target = hover(outer, content, "SELECT z", 0, 7)
                self.assertEqual(("z", "transform.x", "integer"), (target["name"], target["owner"], target["type"]))
        struct, content = self.sql("SELECT amount.x FROM source.orders AS amount")
        self.assertEqual("alias", hover(struct, content, "amount", 1)["kind"])
        self.assertIsNone(hover(struct, content, "amount.x", 0, 7))  # a struct field has no owner

    def test_nested_scopes_and_union(self):
        result, content = self.sql(
            "SELECT d.total FROM (SELECT customer_id, sum(amount) AS total FROM source.orders GROUP BY ALL) d"
        )
        self.assertEqual(
            {"kind": "column", "name": "total", "owner": "d", "origin": "inferred", "type": "BIGINT"},
            hover(result, content, "d.total", 0, 2),
        )
        self.assertEqual("the subquery", hover(result, content, ") d", 0, 2)["of"])
        self.assertEqual("source.orders", hover(result, content, "amount")["owner"])
        correlated, content = self.sql(
            "SELECT o.order_id FROM source.orders o WHERE EXISTS (\n"
            "SELECT 1 FROM source.customers c WHERE c.customer_id = o.customer_id AND segment <> status)"
        )
        self.assertEqual("source.orders", hover(correlated, content, "status")["owner"])
        self.assertEqual("source.customers", hover(correlated, content, "segment")["owner"])
        union, content = self.sql(
            "WITH u AS (SELECT order_id, amount FROM source.orders UNION ALL SELECT customer_id, 1 FROM source.customers)\n"
            "SELECT u.amount FROM u"
        )
        self.assertEqual(
            {"kind": "column", "name": "amount", "owner": "u", "origin": "inferred", "type": "integer"},
            hover(union, content, "u.amount", 0, 2),
        )
        by_name, content = self.sql(
            "WITH u AS (SELECT order_id FROM source.orders UNION ALL BY NAME SELECT segment FROM source.customers)\n"
            "SELECT u.segment FROM u"
        )
        self.assertEqual("string", hover(by_name, content, "u.segment", 0, 2)["type"])
        # A positional UNION is named by its first branch; later branch aliases have no owner.
        positional, content = self.sql("SELECT order_id AS a FROM source.orders UNION ALL SELECT 1 AS b FROM source.customers")
        self.assertEqual("transform.x", hover(positional, content, "AS a", 0, 3)["owner"])
        self.assertNotIn("owner", hover(positional, content, "AS b", 0, 3))

    def test_types_from_each_origin(self):
        result, content = self.sql(
            "SELECT s.score, s.id, s.id + 1 AS next, s.score * 2 AS doubled FROM source.scored s", ("source.scored",),
        )
        self.assertEqual([], result["diagnostics"])
        # A dtype sqlglot cannot build is still shown as written; only types computed from it are lost.
        self.assertEqual(("float64", "declared"), (hover(result, content, "s.score", 0, 2)["type"], hover(result, content, "s.score", 0, 2)["origin"]))
        self.assertEqual("integer", hover(result, content, "s.id", 0, 2)["type"])
        self.assertEqual("INT", hover(result, content, "next")["type"])
        self.assertNotIn("type", hover(result, content, "doubled"))
        logged, content = self.sql("SELECT l.event_id FROM source.logged l", ("source.logged",))
        self.assertEqual(
            {"kind": "column", "name": "event_id", "owner": "source.logged", "origin": "last_run", "type": "BIGINT"},
            hover(logged, content, "event_id"),
        )
        partial, content = self.sql("SELECT p.id, p.extra FROM source.partial p", ("source.partial",))
        # Declared wins; the last-run type is added only when it differs (string and VARCHAR do not).
        self.assertEqual(
            {"kind": "column", "name": "id", "owner": "source.partial", "origin": "declared", "type": "string"},
            hover(partial, content, "p.id", 0, 2),
        )
        self.assertEqual(("last_run", "BIGINT"), (hover(partial, content, "extra")["origin"], hover(partial, content, "extra")["type"]))
        inferred, content = self.sql("SELECT l.lifetime_value, l.customer_id FROM transform.customer_ltv l", ("transform.customer_ltv",))
        self.assertEqual(
            {"kind": "column", "name": "lifetime_value", "owner": "transform.customer_ltv", "origin": "inferred", "type": "BIGINT"},
            hover(inferred, content, "lifetime_value"),
        )
        self.assertEqual("string", hover(inferred, content, "customer_id")["type"])
        self.assertEqual(
            {"kind": "node", "name": "transform.customer_ltv", "file": "seeknal/transforms/customer_ltv.yml", "columns": 5, "origin": "inferred"},
            hover(inferred, content, "transform.customer_ltv", 1),
        )

    def test_column_ranges_skip_literals(self):
        result, content = self.sql("SELECT status->>'status' AS s FROM source.orders")
        self.assertEqual("source.orders", hover(result, content, "status")["owner"])
        self.assertIsNone(hover(result, content, "'status'", 0, 2))
        # The M3 diagnostic marks the column, not the string literal with the same text.
        typo, content = self.sql("SELECT statu->>'statu' AS s FROM source.orders")
        self.assertEqual(
            [(2, "unknown-column", 6, 9, 6, 14)], brief(typo),
        )

    def test_long_single_line_sql_stays_linear(self):
        sql = "SELECT '" + "x" * 150_000 + "' AS pad, " + ", ".join(f"amount AS a{index}" for index in range(1000))
        content = "kind: transform\nname: x\ninputs:\n  - ref: source.orders\ntransform: " + sql + ", nope FROM source.orders\n"
        started = time.perf_counter()
        result = studio_lint.lint(self.project, "seeknal/transforms/x.yml", content)
        self.assertLess(time.perf_counter() - started, 1.5)
        self.assertEqual(["unknown-column"], [item["code"] for item in result["diagnostics"]])
        self.assertTrue(result["symbols"])

    def test_symbol_export_failure_keeps_diagnostics(self):
        original = studio_lint.Symbols.export
        studio_lint.Symbols.export = lambda self, lines, column: 1 / 0
        try:
            result, _ = self.sql("SELECT nope FROM source.orders")
        finally:
            studio_lint.Symbols.export = original
        self.assertEqual((["unknown-column"], [], []), ([item["code"] for item in result["diagnostics"]], result["targets"], result["symbols"]))

    def test_large_statements_are_not_annotated(self):
        small, content = self.sql("SELECT " + ", ".join(f"amount + {index} AS a{index}" for index in range(50)) + " FROM source.orders")
        self.assertEqual("INT", hover(small, content, "AS a7", 0, 3)["type"])
        large, content = self.sql("SELECT " + ", ".join(f"amount + {index} AS a{index}" for index in range(400)) + " FROM source.orders")
        self.assertNotIn("type", hover(large, content, "AS a7", 0, 3))
        self.assertEqual("integer", hover(large, content, "amount")["type"])

    def test_type_annotation_is_skipped_past_its_budget(self):
        original = studio_lint.ANNOTATE_BUDGET
        studio_lint.ANNOTATE_BUDGET = 0
        try:
            result, content = self.sql("SELECT s.id + 1 AS next, s.id FROM source.scored s", ("source.scored",))
        finally:
            studio_lint.ANNOTATE_BUDGET = original
        self.assertNotIn("type", hover(result, content, "next"))
        self.assertEqual("integer", hover(result, content, "s.id", 0, 2)["type"])

    def test_inexact_ranges_produce_no_symbols(self):
        for transform in (">\n  SELECT o.amount FROM\n  source.orders o\n", '"SELECT amount FROM source.orders"\n'):
            with self.subTest(transform):
                content = "kind: transform\nname: x\ninputs:\n  - ref: source.orders\ntransform: " + transform
                result = studio_lint.lint(self.project, "seeknal/transforms/x.yml", content)
                self.assertEqual([[3, 9, 3, 22, 0]], result["symbols"])
                self.assertEqual("node", result["targets"][0]["kind"])
        templated, content = self.sql("SELECT amount AS {{ name }} FROM source.orders")
        self.assertIsNone(hover(templated, content, "{{ name }}", 0, 3))
        self.assertEqual("source.orders", hover(templated, content, "amount")["owner"])

    def test_non_bmp_characters_shift_symbol_positions(self):
        result, content = self.sql("SELECT '😀' AS e, o.amount FROM source.orders o")
        self.assertIn([6, 22, 6, 28, result["targets"].index(hover(result, content, "amount"))], result["symbols"])
        self.assertEqual("source.orders", hover(result, content, "amount")["owner"])
        self.assertEqual({"start": {"line": 6, "character": 17}, "end": {"line": 6, "character": 18}}, hover(result, content, "AS e", 0, 3)["range"])

    def test_symbol_and_target_caps(self):
        sql = "SELECT " + ", ".join(f"amount AS a{index}" for index in range(40)) + " FROM source.orders"
        full, full_content = self.sql(sql)
        originals = (studio_lint.MAX_SYMBOLS, studio_lint.MAX_TARGETS)
        try:
            studio_lint.MAX_SYMBOLS = 10
            capped, _ = self.sql(sql)
            self.assertEqual(10, len(capped["symbols"]))
            studio_lint.MAX_SYMBOLS, studio_lint.MAX_TARGETS = originals[0], 3
            few, _ = self.sql(sql)
            self.assertEqual(3, len(few["targets"]))
            self.assertTrue(all(symbol[4] < 3 for symbol in few["symbols"]))
        finally:
            studio_lint.MAX_SYMBOLS, studio_lint.MAX_TARGETS = originals
        self.assertNotIn("symbols", [item["code"] for item in full["skipped"]])
        for result in (capped, few):
            self.assertIn("symbols", [item["code"] for item in result["skipped"]])
            self.assertEqual(full["diagnostics"], result["diagnostics"])
        long_name = "a" * 5000
        clipped, _ = self.sql(f"SELECT amount AS {long_name} FROM source.orders")
        self.assertTrue(all(len(target["name"]) <= studio_lint.VALUE_LIMIT for target in clipped["targets"]))
        # File paths are never clipped (navigation needs them whole); a path past the limit is dropped.
        original = studio_lint.PATH_LIMIT
        studio_lint.PATH_LIMIT = 10
        try:
            dropped, content = self.sql("SELECT amount FROM source.orders")
        finally:
            studio_lint.PATH_LIMIT = original
        self.assertEqual({"kind": "node", "columns": 5, "origin": "declared"}, hover(dropped, content, "source.orders", 1))
        self.assertEqual("seeknal/sources/orders.yml", hover(full, full_content, "source.orders", 1)["file"])

    def test_python_and_unparsed_files_have_no_symbols(self):
        python = studio_lint.lint(self.project, "seeknal/pipelines/a.py", "x = 1\n")
        self.assertEqual(([], []), (python["targets"], python["symbols"]))
        broken = studio_lint.lint(self.project, "seeknal/transforms/x.yml", "kind: transform\nname: x: y\n")
        self.assertEqual(([], []), (broken["targets"], broken["symbols"]))


class HoverAcceptanceTests(unittest.TestCase):
    """M4.1: `amount` in the demo's clean_orders transform, which reads source.orders."""

    def amount(self, project: Path) -> dict:
        content = (project / CLEAN_ORDERS).read_text()
        result = studio_lint.lint(project, CLEAN_ORDERS, content)
        self.assertEqual([], result["diagnostics"])
        return hover(result, content, "o.amount", 0, 2)

    def test_with_last_run_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = copy_demo_with_target(Path(temporary))
            before = tree_state(project)
            self.assertEqual(
                {"kind": "column", "name": "amount", "owner": "source.orders", "origin": "declared",
                 "type": "integer", "last_run_type": "BIGINT"},
                self.amount(project),
            )
            self.assertEqual(before, tree_state(project))
            content = (project / CLEAN_ORDERS).read_text()
            # The node keeps its declared origin although its columns are read from the last run.
            node = hover(studio_lint.lint(project, CLEAN_ORDERS, content), content, "source.orders")
            self.assertEqual(("declared", 5), (node["origin"], node["columns"]))
            (project / "target" / "intermediate" / "source_orders.parquet").unlink()
            import pyarrow as arrow
            import pyarrow.parquet as parquet

            parquet.write_table(arrow.table({"order_id": ["o"], "amount": [1]}), project / "target" / "intermediate" / "source_orders.parquet")
            node = hover(studio_lint.lint(project, CLEAN_ORDERS, content), content, "source.orders")
            self.assertEqual(("declared", 5), (node["origin"], node["columns"]))  # the declared count, not the last run's

    def test_without_last_run_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            self.assertEqual(
                {"kind": "column", "name": "amount", "owner": "source.orders", "origin": "declared", "type": "integer"},
                self.amount(copy_demo(Path(temporary))),
            )


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.project = copy_demo(Path(self.temporary.name))

    def tearDown(self):
        self.temporary.cleanup()

    def bridge(self, path: str, content: str) -> dict:
        result = subprocess.run(
            [sys.executable, str(ROOT / "engine_bridge.py"), "diagnostics", str(self.project)],
            cwd=self.project, env=clean_environment(), input=json.dumps({"path": path, "content": content}),
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_linting_never_executes_project_code_or_writes(self):
        marker = Path(self.temporary.name) / "imported.marker"
        node = self.project / "seeknal" / "pipelines" / "evil.py"
        node.parent.mkdir()
        node.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('x')\n")
        before = tree_state(self.project)
        content = (self.project / CLEAN_ORDERS).read_text().replace("  SELECT\n", "  SELEC\n", 1)
        self.assertEqual([(1, "sql-syntax", 4, 2, 4, 7)], brief(self.bridge(CLEAN_ORDERS, content)))
        self.assertEqual([], self.bridge("seeknal/pipelines/evil.py", node.read_text())["diagnostics"])
        self.assertFalse(marker.exists())
        self.assertEqual(before, tree_state(self.project))

    def test_bridge_lint_latency(self):
        content = (self.project / CLEAN_ORDERS).read_text()
        timings = []
        for _ in range(20):
            started = time.perf_counter()
            self.assertEqual([], self.bridge(CLEAN_ORDERS, content)["diagnostics"])
            timings.append(time.perf_counter() - started)
        timings.sort()
        p95 = timings[int(len(timings) * 0.95) - 1]
        print(f"\ndiagnostics bridge latency: p50 {timings[len(timings) // 2] * 1000:.0f} ms, "
              f"p95 {p95 * 1000:.0f} ms", file=sys.stderr)
        self.assertLess(p95, 1.0)


def load_server():
    spec = importlib.util.spec_from_file_location("studio_diagnostics_server", ROOT / "server.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module


class DiagnosticsRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.project = copy_demo(Path(cls.temporary.name))
        cls.previous = os.environ.get("SEEKNAL_STUDIO_PROJECT")
        os.environ["SEEKNAL_STUDIO_PROJECT"] = str(cls.project)
        cls.server = load_server()
        cls.httpd = cls.server.ThreadingHTTPServer(("127.0.0.1", 0), cls.server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.server.HOSTS = {f"127.0.0.1:{cls.port}"}
        cls.server.ORIGINS = {f"http://127.0.0.1:{cls.port}"}
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.server.REPL.close()
        if cls.previous is None:
            os.environ.pop("SEEKNAL_STUDIO_PROJECT", None)
        else:
            os.environ["SEEKNAL_STUDIO_PROJECT"] = cls.previous
        cls.temporary.cleanup()

    def post(self, payload: dict | bytes) -> tuple[int, dict]:
        request = Request(
            f"http://127.0.0.1:{self.port}/api/diagnostics",
            data=payload if isinstance(payload, bytes) else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        try:
            with urlopen(request, timeout=30) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    def fake_bridge(self, body: str) -> Path:
        script = Path(self.temporary.name) / "fake_bridge.py"
        script.write_text(body)
        return script

    def test_response_shape_and_version_echo(self):
        content = (self.project / CLEAN_ORDERS).read_text().replace("  SELECT\n", "  SELEC\n", 1)
        status, result = self.post({"path": CLEAN_ORDERS, "content": content, "version": 7})
        self.assertEqual(200, status, result)
        self.assertEqual(CLEAN_ORDERS, result["path"])
        self.assertEqual(7, result["version"])
        self.assertRegex(result["content_sha256"], "^[0-9a-f]{64}$")
        self.assertIsInstance(result["elapsed_ms"], int)
        self.assertNotIn("unavailable", result)
        self.assertEqual([(1, "sql-syntax", 4, 2, 4, 7)], brief(result))
        self.assertEqual("seeknal-studio", result["diagnostics"][0]["source"])

    def test_invalid_requests_are_rejected(self):
        # The server refuses an oversized body without reading it, so the client may
        # see the 400 or a reset connection depending on timing; both are a refusal.
        try:
            status, _ = self.post({"path": CLEAN_ORDERS, "content": "x" * 300_001, "version": 1})
        except (ConnectionResetError, BrokenPipeError, URLError):
            status = 400
        self.assertEqual(400, status)
        status, _ = self.post({"path": "../outside.yml", "content": "", "version": 1})
        self.assertEqual(400, status)
        status, _ = self.post({"path": CLEAN_ORDERS, "content": "", "version": "1"})
        self.assertEqual(400, status)

    def test_internal_editor_snapshot_path_is_accepted(self):
        snapshot = self.project / ".seeknal" / "drafts" / ".editor-0123abcd.yml"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        content = (self.project / CLEAN_ORDERS).read_text()
        snapshot.write_text(content)
        try:
            status, result = self.post({"path": ".seeknal/drafts/.editor-0123abcd.yml", "content": content, "version": 5})
        finally:
            snapshot.unlink()
        self.assertEqual((200, []), (status, result["diagnostics"]))

    def test_symbols_are_passed_through(self):
        content = (self.project / CLEAN_ORDERS).read_text()
        status, result = self.post({"path": CLEAN_ORDERS, "content": content, "version": 8})
        self.assertEqual((200, []), (status, result["diagnostics"]))
        self.assertEqual("source.orders", hover(result, content, "o.amount", 0, 2)["owner"])
        original = self.server.BRIDGE
        try:
            self.server.BRIDGE = self.fake_bridge(
                "import json\nprint(json.dumps({'diagnostics': [], 'targets': {'x': 1}, 'symbols': 'junk'}))\n"
            )
            status, result = self.post({"path": CLEAN_ORDERS, "content": content, "version": 9})
            self.assertEqual((200, [], []), (status, result["targets"], result["symbols"]))
            self.server.BRIDGE = self.fake_bridge("import sys\nsys.exit('bridge exploded')\n")
            status, result = self.post({"path": CLEAN_ORDERS, "content": content, "version": 10})
            self.assertEqual(([], []), (result["targets"], result["symbols"]))
        finally:
            self.server.BRIDGE = original

    def test_bridge_failure_and_timeout_report_unavailable(self):
        original = (self.server.BRIDGE, self.server.DIAGNOSTICS_TIMEOUT)
        try:
            self.server.BRIDGE = self.fake_bridge("import sys\nsys.exit('bridge exploded')\n")
            status, result = self.post({"path": CLEAN_ORDERS, "content": "kind: transform\n", "version": 2})
            self.assertEqual((200, 2, []), (status, result["version"], result["diagnostics"]))
            self.assertIn("bridge exploded", result["unavailable"])
            self.server.BRIDGE = self.fake_bridge("import time\ntime.sleep(10)\n")
            self.server.DIAGNOSTICS_TIMEOUT = 0.5
            status, result = self.post({"path": CLEAN_ORDERS, "content": "kind: transform\n", "version": 3})
            self.assertEqual((200, []), (status, result["diagnostics"]))
            self.assertIn("timed out", result["unavailable"])
        finally:
            self.server.BRIDGE, self.server.DIAGNOSTICS_TIMEOUT = original

    def test_busy_lint_does_not_queue(self):
        original = self.server.DIAGNOSTICS_WAIT
        self.server.DIAGNOSTICS_WAIT = 0.05
        self.server.DIAGNOSTICS_LOCK.acquire()
        try:
            status, result = self.post({"path": CLEAN_ORDERS, "content": "kind: transform\n", "version": 4})
        finally:
            self.server.DIAGNOSTICS_LOCK.release()
            self.server.DIAGNOSTICS_WAIT = original
        self.assertEqual((200, []), (status, result["diagnostics"]))
        self.assertIn("another lint", result["unavailable"])


if __name__ == "__main__":
    unittest.main()
