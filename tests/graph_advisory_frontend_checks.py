from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class GraphAdvisoryFrontendChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (ROOT / "app.js").read_text()

    def test_normalization_and_status_contracts(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = r"""
          const assert = require('node:assert/strict');
          const { normalizeGraph, graphAdvisorySummary, graphStatusText, graphEmptyText } = require('./app.js');
          const nodes = Array.from({ length: 6 }, (_, index) => ({ id: `node.${index}`, name: `n${index}`, kind: 'transform' }));
          const complete = normalizeGraph({ nodes, edges: [], advisory: { complete: true, issues: [] } });
          assert.equal(complete.nodes.length, 6);
          assert.deepEqual(complete.advisory, { complete: true, issues: [] });
          assert.equal(graphAdvisorySummary(complete), '');
          assert.equal(graphStatusText(complete), 'graph current');
          assert.equal(graphStatusText(complete, { dirty: true }), 'saved graph · buffer modified');

          const incomplete = normalizeGraph({
            nodes: [], edges: [],
            advisory: { complete: false, issues: [{ path: 'seeknal/nodes/dynamic.py', reason: 'Decorator arguments are dynamic' }] },
          });
          assert.deepEqual(incomplete.advisory, {
            complete: false,
            issues: [{ path: 'seeknal/nodes/dynamic.py', reason: 'Decorator arguments are dynamic' }],
          });
          assert.equal(graphAdvisorySummary(incomplete), 'graph incomplete · 1 definition skipped');
          assert.equal(graphStatusText(incomplete), 'graph incomplete · 1 definition skipped');
          assert.equal(graphStatusText(incomplete, { dirty: true }), 'saved graph · buffer modified · graph incomplete · 1 definition skipped');
          assert.equal(graphStatusText({ ...incomplete, fresh: false }), 'graph stale · validate or run · graph incomplete · 1 definition skipped');
          assert.equal(graphStatusText(incomplete, { query: 'customer', matches: 1, visible: 2 }), '1 match · 2 in context · graph incomplete · 1 definition skipped');
          assert.equal(graphStatusText(incomplete, { query: 'missing', matches: 0, visible: 0 }), 'no matches · reset search · graph incomplete · 1 definition skipped');
          assert.equal(graphEmptyText(incomplete), 'The graph is incomplete because 1 pipeline definition was skipped.');
          assert.equal(graphEmptyText(complete), 'This project has no pipeline nodes yet. A new node starts as a draft. Apply the draft to add it here.');
          assert.equal(graphEmptyText(incomplete, 'missing'), 'No pipeline nodes match “missing”. Reset search to restore the graph.');
          const unexplained = normalizeGraph({ nodes: [], edges: [], advisory: { complete: false, issues: [] } });
          assert.equal(graphStatusText(unexplained), 'graph incomplete');
          assert.equal(graphEmptyText(unexplained), 'The graph is incomplete because some pipeline definitions could not be inspected.');

          const clipped = normalizeGraph({ nodes: [], edges: [], advisory: { complete: true, issues: [
            { path: 'p'.repeat(700), reason: 'r'.repeat(700) }, { path: 'ignored.py', reason: '' }, null,
          ] } });
          assert.equal(clipped.advisory.complete, false);
          assert.equal(clipped.advisory.issues.length, 1);
          assert.equal(clipped.advisory.issues[0].path.length, 500);
          assert.equal(clipped.advisory.issues[0].reason.length, 500);
        """
        result = subprocess.run([node, "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dynamic_status_uses_text_only_and_preserves_search_advisory(self):
        self.assertIn('status.textContent = graphStatusText(', self.app)
        self.assertIn('status.title = incomplete ?', self.app)
        self.assertNotIn('status.innerHTML = graphStatusText(', self.app)
        self.assertIn('renderGraphStatus({ query, matches: matchCount, visible: visibleNodes.length })', self.app)
        self.assertIn('message.textContent = graphEmptyText(state.graph, state.graphQuery)', self.app)
        self.assertIn('renderGraphStatus();', self.app)


if __name__ == "__main__":
    unittest.main()
