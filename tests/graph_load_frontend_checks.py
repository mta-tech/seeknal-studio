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

    def test_overlapping_refreshes_queue_one_follow_up(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = r"""
const pending = [];
const api = () => new Promise(resolve => pending.push(resolve));
const elements = {};
const $ = selector => (elements[selector] ||= { textContent: "" });
const state = { graphLoading: false, graphError: null, graphRefreshQueued: false, graphRefreshFollowUp: null, graphRefreshResolve: null, graph: null, selectedFile: null };
const normalizeGraph = graph => graph;
let renders = 0;
const renderGraph = () => { renders += 1; };
const scheduleDiagnostics = () => {};
const setStatus = () => {};
const showError = () => {};
""" + function_source("refreshGraph") + function_source("runQueuedGraphRefresh") + r"""
(async () => {
  const first = refreshGraph();
  const seen = [];
  // A save and a finished job during the refresh: both await the follow-up.
  const queued = [refreshGraph(), refreshGraph()].map(promise => promise.then(() => seen.push(state.graph && state.graph.version)));
  const during = pending.length;
  pending.shift()({ version: 1 }); await first;
  await new Promise(resolve => setTimeout(resolve, 0));
  const followUps = pending.length, beforeFollowUp = seen.length;
  pending.shift()({ version: 2 });
  await Promise.all(queued);
  console.log(JSON.stringify({ during, followUps, beforeFollowUp, seen, after: pending.length, graph: state.graph, loading: state.graphLoading, queued: state.graphRefreshQueued }));
})();
"""
        result = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True).stdout)
        self.assertEqual({"during": 1, "followUps": 1, "beforeFollowUp": 0, "seen": [2, 2], "after": 0,
                          "graph": {"version": 2}, "loading": False, "queued": False}, result)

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
