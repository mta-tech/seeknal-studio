from __future__ import annotations

import json
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine_bridge  # noqa: E402
from runtime_resolver import resolve_runtime  # noqa: E402


PYTHON = resolve_runtime().python


STATIC_PIPELINE = """from pathlib import Path
from seeknal.pipeline import source, transform

Path({marker!r}).write_text('imported')

@source(name='raw', source='csv', table='data/raw.csv', columns={{'id': 'integer'}})
def raw():
    pass

@transform(name='clean', inputs=['source.raw'], tags=['safe'])
def clean(ctx):
    return ctx.ref('source.raw')
"""


def project_at(root: Path) -> Path:
    project = root / "project"
    (project / "seeknal" / "pipelines").mkdir(parents=True)
    (project / "target").mkdir()
    (project / "target" / "run_state.json").write_text("{}")
    return project


class AdvisoryGraphTests(unittest.TestCase):
    def test_cli_graph_keeps_sdk_warnings_out_of_json_reply(self) -> None:
        def noisy_graph(_project):
            print("2026-11-12 WARNING: synthetic SDK path warning")
            return {"nodes": [], "edges": []}

        output, errors = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["engine_bridge.py", "graph", "/tmp/synthetic-graph"]), \
                patch.object(engine_bridge, "graph", side_effect=noisy_graph), \
                redirect_stdout(output), redirect_stderr(errors):
            engine_bridge.main()
        self.assertEqual({"nodes": [], "edges": []}, json.loads(output.getvalue()))
        self.assertIn("synthetic SDK path warning", errors.getvalue())

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project = project_at(Path(self.temporary.name))
        self.marker = Path(self.temporary.name) / "imported"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write_pipeline(self, content: str, name: str = "nodes.py") -> Path:
        path = self.project / "seeknal" / "pipelines" / name
        path.write_text(content)
        return path

    def test_direct_graph_discovers_literal_python_without_importing_it(self) -> None:
        self.write_pipeline(STATIC_PIPELINE.format(marker=str(self.marker)))
        result = engine_bridge.graph(self.project)
        self.assertFalse(self.marker.exists())
        self.assertEqual(["source.raw", "transform.clean"], [node["id"] for node in result["nodes"]])
        self.assertEqual(["id"], result["nodes"][0]["columns"])
        self.assertEqual(
            [{"source": "source.raw", "target": "transform.clean"}],
            result["edges"],
        )
        self.assertEqual({"complete": True, "issues": []}, result["advisory"])

    def test_subprocess_graph_does_not_execute_top_level_python(self) -> None:
        self.write_pipeline(STATIC_PIPELINE.format(marker=str(self.marker)))
        result = subprocess.run(
            [str(PYTHON), str(ROOT / "engine_bridge.py"), "graph", str(self.project)],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(2, len(payload["nodes"]))
        self.assertFalse(self.marker.exists())

    def test_literal_decorator_inputs_and_ctx_refs_are_merged_without_duplicate_edges(self) -> None:
        self.write_pipeline(
            "from seeknal.pipeline import source, transform\n"
            "@source(name='a')\ndef a(): pass\n"
            "@source(name='b')\ndef b(): pass\n"
            "@transform(inputs=['source.a'])\n"
            "def combined(ctx):\n"
            "    left = ctx.ref('source.a')\n"
            "    right = ctx.ref('source.b')\n"
            "    return left, right\n"
        )
        result = engine_bridge.graph(self.project)
        self.assertEqual(
            {("source.a", "transform.combined"), ("source.b", "transform.combined")},
            {(edge["source"], edge["target"]) for edge in result["edges"]},
        )
        self.assertTrue(result["advisory"]["complete"])

    def test_dynamic_metadata_and_dependencies_are_explicitly_incomplete(self) -> None:
        self.write_pipeline(
            "from seeknal.pipeline import source, transform\n"
            "NAME = 'dynamic'\nUPSTREAM = 'source.raw'\n"
            "@source(name=NAME)\ndef omitted(): pass\n"
            "@transform(name='kept')\ndef kept(ctx): return ctx.ref(UPSTREAM)\n"
        )
        result = engine_bridge.graph(self.project)
        self.assertEqual(["transform.kept"], [node["id"] for node in result["nodes"]])
        self.assertFalse(result["advisory"]["complete"])
        reasons = " ".join(issue["reason"] for issue in result["advisory"]["issues"])
        self.assertIn("name", reasons)
        self.assertIn("dynamic ctx.ref", reasons)

    def test_nested_helpers_do_not_create_false_direct_lineage(self) -> None:
        self.write_pipeline(
            "from seeknal.pipeline import source, transform\n"
            "@source(name='a')\ndef a(): pass\n"
            "@transform(name='x')\ndef x(ctx):\n"
            "    def unused(): return ctx.ref('source.a')\n"
            "    unused_lambda = lambda: ctx.ref('source.a')\n"
            "    class Unused: value = lambda self: ctx.ref('source.a')\n"
            "    return 1\n"
        )
        result = engine_bridge.graph(self.project)
        self.assertEqual([], result["edges"])
        self.assertFalse(result["advisory"]["complete"])
        self.assertIn("nested-scope", result["advisory"]["issues"][0]["reason"])

    def test_malformed_python_is_skipped_with_an_advisory_issue(self) -> None:
        self.write_pipeline("@transform(name='broken')\ndef broken(:\n")
        result = engine_bridge.graph(self.project)
        self.assertEqual([], result["nodes"])
        self.assertFalse(result["advisory"]["complete"])
        self.assertIn("could not be parsed", result["advisory"]["issues"][0]["reason"])

    def test_import_alias_is_resolved_and_dynamic_decorator_alias_is_incomplete(self) -> None:
        self.write_pipeline(
            "from seeknal.pipeline import transform as pipeline_transform\n"
            "DECORATOR = pipeline_transform\n"
            "@pipeline_transform(name='known')\ndef known(ctx): pass\n"
            "@DECORATOR(name='unknown')\ndef unknown(ctx): pass\n"
        )
        result = engine_bridge.graph(self.project)
        self.assertEqual(["transform.known"], [node["id"] for node in result["nodes"]])
        self.assertFalse(result["advisory"]["complete"])
        self.assertIn("could not be identified statically", result["advisory"]["issues"][0]["reason"])

    @unittest.skipUnless(hasattr(Path, "symlink_to"), "symlinks unavailable")
    def test_symlinked_python_is_never_read_or_executed(self) -> None:
        outside = Path(self.temporary.name) / "outside.py"
        outside.write_text(STATIC_PIPELINE.format(marker=str(self.marker)))
        link = self.project / "seeknal" / "pipelines" / "linked.py"
        link.symlink_to(outside)
        result = engine_bridge.graph(self.project)
        self.assertEqual([], result["nodes"])
        self.assertFalse(result["advisory"]["complete"])
        self.assertIn("unsafe", result["advisory"]["issues"][0]["reason"])
        self.assertFalse(self.marker.exists())

    def test_external_yaml_leaf_and_parent_symlinks_are_advisory_only(self) -> None:
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        yaml = "kind: source\nname: external\nsource: csv\ntable: data.csv\n"
        (outside / "external.yml").write_text(yaml)
        nodes = self.project / "seeknal" / "sources"
        nodes.mkdir()
        (nodes / "leaf.yml").symlink_to(outside / "external.yml")
        (self.project / "seeknal" / "linked-sources").symlink_to(outside, target_is_directory=True)

        result = engine_bridge.graph(self.project)
        self.assertEqual([], result["nodes"])
        self.assertFalse(result["advisory"]["complete"])
        paths = {issue["path"] for issue in result["advisory"]["issues"]}
        self.assertIn("seeknal/sources/leaf.yml", paths)
        self.assertIn("seeknal/linked-sources", paths)


if __name__ == "__main__":
    unittest.main()
