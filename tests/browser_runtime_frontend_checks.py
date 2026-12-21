"""Exercise the shared page against synthetic, in-memory browser adapter responses."""
from pathlib import Path
import unittest
from urllib.parse import urlsplit

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


ROOT = Path(__file__).resolve().parents[1]
LOG = """Execution Summary
============================================================
  Total nodes:    5
  Executed:       1
  Skipped:        4
  Duration:       0.1s
[ERR] 4 of 5 steps need the desktop version, so this run is not complete.
[ERR] Not everything was done for: input. See "Attention" above.
"""


@unittest.skipUnless(sync_playwright, "requires Playwright and Chrome")
class BrowserRuntime(unittest.TestCase):
    def setUp(self):
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        browser = driver.chromium.launch(channel="chrome")
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.requests = []
        self.page.route("**/*", self.respond)
        self.runtime = "browser"
        self.log = LOG

    def respond(self, route):
        path = urlsplit(route.request.url).path
        self.requests.append(path)
        if path in ("/index.html", "/app.js", "/styles.css"):
            return route.fulfill(path=ROOT / path[1:])
        nodes = [dict(id=name, name=name, kind=kind, path=name + ext)
                 for name, kind, ext in [
                     ("input", "source", ".yml"), ("py", "transform", ".py"),
                     ("features", "feature_group", ".yml"), ("rollup", "second_order_aggregation", ".yml"),
                     ("downstream", "transform", ".yml")]]
        job = dict(action="run", id="sample", status="failed", exit_code=1, logs=self.log)
        route.fulfill(json={
            "/api/state": dict(project="Sample", trusted=True, runtime_id=self.runtime),
            "/api/graph": dict(nodes=nodes, edges=[dict(source="py", target="downstream")]),
            "/api/jobs": dict(jobs=[job]), "/api/jobs/sample": job,
            "/api/agent/status": dict(configured=True, state="failed"),
        }.get(path, {}))

    def open(self):
        self.page.goto("https://studio.invalid/index.html")
        self.page.wait_for_function("window.studio?.state.loaded", timeout=3000)

    def test_preview(self):
        self.open()
        header = self.page.locator(".stage-header").inner_text()
        for name in ("py", "features", "rollup", "downstream"):
            self.assertIn(name, header)
        self.assertNotIn("input", header)
        self.assertEqual(self.page.locator(".stage-header a").count(), 1)

    def test_partial_history_and_poll(self):
        self.open()
        self.assertIn("partial (desktop needed)", self.page.text_content("#logs-job-list"))
        self.page.evaluate("pollJob('sample')")
        self.assertIn("partial (desktop needed)", self.page.inner_text("#run-title"))
        self.assertNotIn("exit 1", self.page.inner_text("#run-detail"))
        self.assertEqual(self.page.inner_text("#problem-count"), "0")

    def test_real_failure(self):
        self.log = "[ERR] missing input\n" + LOG
        self.open()
        self.assertIn("failed", self.page.inner_text("#run-title"))

    def test_agent(self):
        self.open()
        self.assertNotIn("/api/agent/status", self.requests)
        self.assertTrue(self.page.locator("#agent-form").is_hidden())
        self.assertTrue(self.page.locator("#agent-configure").is_disabled())
        self.assertEqual(self.page.locator(".agent-setup a").count(), 1)
        self.assertEqual(self.page.locator("#agent-panel a").count(), 1)
        self.assertEqual(self.page.text_content("#settings-agent-authority"), "Not available in the browser")

    def test_environment(self):
        self.open()
        self.page.evaluate("activateEditorView('config'); activateEditorView('config')")
        self.assertNotIn("/api/environment", self.requests)
        self.assertTrue(self.page.locator("#environment-form").evaluate("el => el.hidden"))
        self.assertEqual(self.page.locator(".environment-card a").count(), 1)

    def test_desktop(self):
        self.runtime = "local"
        self.open()
        self.assertIn("failed", self.page.inner_text("#run-title"))
        self.assertIn("exit 1", self.page.inner_text("#run-detail"))
        self.assertFalse(self.page.locator("#agent-form").evaluate("el => el.hidden"))
        with self.page.expect_response("**/api/environment"):
            self.page.evaluate("activateEditorView('config')")
        self.assertIn("/api/environment", self.requests)


if __name__ == "__main__":
    unittest.main()
