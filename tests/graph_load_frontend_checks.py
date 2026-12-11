"""A failed /api/graph shows the error and a Retry, not an endless loading text.

Run with: python3 tests/graph_load_frontend_checks.py
"""

from pathlib import Path
import json
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "app.js").read_text()


def function_source(name: str) -> str:
    match = re.search(rf"(?:async )?function {name}\(.*?\n}}\n", APP, re.DOTALL)
    if match is None:
        raise AssertionError(f"{name} not found in app.js")
    return match.group(0)


HARNESS = r"""
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.listeners = {}; this.textContent = ""; this.className = ""; }
  append(...items) { this.children.push(...items); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
}
const document = { createElement: tag => new Element(tag) };
let refreshes = 0;
const refreshGraph = async () => { refreshes += 1; };
const state = { graphError: null, graphLoading: false };
const text = element => [element.textContent, ...element.children.map(text)].join(" ");
const render = () => { const root = new Element("div"); renderGraphUnavailable(root); return root.children[0]; };
"""


class GraphLoadChecks(unittest.TestCase):
    def run_node(self, body: str):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = HARNESS + function_source("renderGraphUnavailable") + body
        result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True)
        return json.loads(result.stdout)

    def test_failed_graph_shows_error_and_retry(self):
        result = self.run_node("""
state.graphError = "Seeknal bridge timed out during graph";
const panel = render();
const retry = panel.children.find(child => child.tag === "button");
retry.listeners.click();
console.log(JSON.stringify({ text: text(panel), role: panel.attributes.role, retry: retry.textContent, refreshes }));
""")
        self.assertIn("Pipeline graph unavailable: Seeknal bridge timed out during graph", result["text"])
        self.assertIn("rerun runtime_setup.py", result["text"])
        self.assertNotIn("Loading pipeline graph", result["text"])
        self.assertEqual("alert", result["role"])
        self.assertEqual("Retry", result["retry"])
        self.assertEqual(1, result["refreshes"])

    def test_retry_shows_loading_until_the_graph_answers(self):
        result = self.run_node("""
state.graphError = null; state.graphLoading = true;
console.log(JSON.stringify({ text: text(render()) }));
""")
        self.assertIn("Loading pipeline graph", result["text"])

    def test_startup_does_not_wait_on_a_failed_graph(self):
        initialize = function_source("initialize")
        self.assertIn('api("/api/graph").catch(error => ({ graphError: error }))', initialize)
        self.assertIn("state.graphLoading = false;", initialize)
        refresh = function_source("refreshGraph")
        self.assertIn("state.graphError = error.message", refresh)
        self.assertIn("state.graphLoading = false;", refresh)
        self.assertIn("renderGraphUnavailable(nodesRoot)", function_source("renderGraph"))


if __name__ == "__main__":
    unittest.main()
