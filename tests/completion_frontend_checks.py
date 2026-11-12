from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CompletionFrontendChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (ROOT / "app.js").read_text()
        cls.html = (ROOT / "index.html").read_text()
        cls.styles = (ROOT / "styles.css").read_text()

    def test_completion_dom_and_accessibility_contract(self):
        self.assertIn('id="completion-popup"', self.html)
        self.assertIn('role="listbox"', self.html)
        self.assertIn('aria-autocomplete="list"', self.html)
        self.assertIn('aria-controls="completion-popup"', self.html)
        self.assertIn('option.setAttribute("role", "option")', self.app)
        self.assertIn('editor.setAttribute("aria-activedescendant"', self.app)
        self.assertIn("completion-option[aria-selected", self.styles)

    def test_pure_completion_contracts(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = r"""
          const assert = require('node:assert/strict');
          const { completionResponseCurrent, completionTrigger, filterCompletionItems, completionCacheUpdate, completionKeyAction } = require('./app.js');
          const current = { path: 'seeknal/transforms/a.yml', version: 9 };
          assert.equal(completionResponseCurrent({ path: current.path, version: 9 }, current), true);
          assert.equal(completionResponseCurrent({ path: current.path, version: 8 }, current), false);
          assert.equal(completionResponseCurrent({ path: 'seeknal/transforms/b.yml', version: 9 }, current), false);
          assert.equal(completionResponseCurrent(null, current), false);

          assert.equal(completionTrigger('transform: |\n  SELECT o.', 25), 'dot');
          assert.equal(completionTrigger("transform: |\n  SELECT * FROM ref('", 34), 'ref');
          assert.equal(completionTrigger('transform: |\n  SELECT * FROM ', 29), 'table');
          assert.equal(completionTrigger('transform: |\n  SELECT am', 25), 'word');
          assert.equal(completionTrigger('x', 1), null);
          assert.equal(completionTrigger('x', 1, true), 'manual');

          const items = [
            { label: 'amount', insertText: 'amount', sortText: '1amount' },
            { label: 'order_amount', insertText: 'amount_total', sortText: '0order' },
            { label: 'customer_id', sortText: '2customer' },
          ];
          assert.deepEqual(filterCompletionItems(items, 'am').map(item => item.label), ['order_amount', 'amount']);
          assert.deepEqual(filterCompletionItems(items, 'cus').map(item => item.label), ['customer_id']);
          assert.deepEqual(filterCompletionItems(items, '').map(item => item.label), ['order_amount', 'amount', 'customer_id']);

          const middle = { content: 'SELECT order_id FROM source.orders', start: 7, end: 15, context: 'column' };
          assert.deepEqual(completionCacheUpdate(middle, middle.content, 10), { query: 'ord', currentEnd: 15, currentCaret: 10 });
          const ref = { content: "SELECT * FROM ref('source.orders')", start: 19, end: 32, context: 'node' };
          assert.deepEqual(completionCacheUpdate(ref, ref.content, 28), { query: 'source.or', currentEnd: 32, currentCaret: 28 });
          const changedRef = "SELECT * FROM ref('source.order-items')";
          assert.deepEqual(completionCacheUpdate(ref, changedRef, 32), { query: 'source.order-', currentEnd: 37, currentCaret: 32 });
          const table = { content: 'SELECT * FROM $input_orders', start: 14, end: 27, context: 'table' };
          assert.deepEqual(completionCacheUpdate(table, table.content, 17), { query: '$in', currentEnd: 27, currentCaret: 17 });
          assert.equal(completionCacheUpdate(ref, "SELECT * FROM ref('source/order')", 25), null);

          const key = (value, extras = {}) => ({ key: value, ...extras });
          assert.equal(completionKeyAction(key(' ', { ctrlKey: true }), false), 'request');
          assert.equal(completionKeyAction(key('i', { metaKey: true }), false), 'request');
          assert.equal(completionKeyAction(key('I', { ctrlKey: true }), false), 'request');
          assert.equal(completionKeyAction(key('ArrowDown'), true), 'next');
          assert.equal(completionKeyAction(key('ArrowUp'), true), 'previous');
          assert.equal(completionKeyAction(key('Enter'), true), 'accept');
          assert.equal(completionKeyAction(key('Tab'), true), 'accept');
          assert.equal(completionKeyAction(key('Escape'), true), 'close');
          assert.equal(completionKeyAction(key('Escape'), false), null);
          assert.equal(completionKeyAction(key('Enter', { isComposing: true }), true), null);
        """
        result = subprocess.run([node, "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_response_gating_and_safe_rendering_are_wired(self):
        self.assertIn("request !== completion.request", self.app)
        self.assertIn("completionResponseCurrent(response, current)", self.app)
        self.assertIn("editor.value !== content", self.app)
        self.assertIn("editor.selectionStart !== caret", self.app)
        self.assertIn("if (error.status === 404) completion.supported = false", self.app)
        self.assertIn("if (request !== completion.request) return", self.app)
        self.assertIn("label.textContent = item.label", self.app)
        self.assertNotIn("option.innerHTML", self.app)

    def test_acceptance_uses_native_undo_path_and_bounded_fallback(self):
        self.assertIn('document.execCommand("insertText", false, text)', self.app)
        self.assertIn('editor.setRangeText(text, start, end, "end")', self.app)
        self.assertIn("editor.selectionStart !== caret", self.app)
        self.assertIn("cache.version !== state.diagnostics.version", self.app)
        self.assertIn("current.slice(0, start) !== cache.content.slice(0, cache.start)", self.app)
        self.assertIn('event.stopPropagation()', self.app)
        self.assertIn('option.addEventListener("mousedown"', self.app)


if __name__ == "__main__":
    unittest.main()
