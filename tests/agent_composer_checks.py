"""Frontend checks for agent modes, failed-turn drafts and save-before-close.

Run with: python3 tests/agent_composer_checks.py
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


def run_node(script: str) -> object:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed")
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


COMPOSER_HARNESS = """
const MAX_AI_BUFFER_BYTES = 256 * 1024;
const element = () => ({ value: "", textContent: "", title: "", placeholder: "", hidden: false, disabled: false });
const elements = {};
const $ = selector => (elements[selector] ||= element());
const fileName = path => path.split("/").pop();
const isViewVisible = () => true;
const agentIsReady = () => true;
const calls = { ask: [], status: [] };
const askAgent = (question, options) => { calls.ask.push({ question, options }); };
const setStatus = (message, tone) => calls.status.push({ message, tone });
const state = {
  agent: { mode: "owned", busy: false },
  selectedFile: "seeknal/transforms/customer_ltv.yml",
  selectedNode: "transform.customer_ltv",
  dirty: false,
  openingFile: false,
  graph: { nodes: [{ id: "transform.customer_ltv", path: "seeknal/transforms/customer_ltv.yml" }] },
};
const nodePath = node => node.path;
const submit = (mode, question = "Which node outputs customer_id?") => {
  $("#agent-mode").value = mode;
  $("#agent-input").value = question;
  submitAgentComposer({ preventDefault() {} });
};
"""


class AgentComposerChecks(unittest.TestCase):
    def composer_script(self, body: str) -> object:
        functions = "".join(function_source(name) for name in (
            "editorAgentContext", "editorAgentUnavailableReason", "composerAgentContext",
            "submitAgentComposer", "renderAgentComposer",
        ))
        return run_node(COMPOSER_HARNESS + functions + body)

    def test_external_mode_sends_no_context_and_hides_the_mode_selector(self):
        result = self.composer_script("""
state.agent.mode = "external";
$("#code-editor").value = "kind: transform\\n";
renderAgentComposer();
const hidden = $("#agent-mode").hidden;
submit("edit");
console.log(JSON.stringify({ hidden, ask: calls.ask, scope: $("#agent-context").textContent }));
""")
        self.assertTrue(result["hidden"])
        self.assertEqual([{"question": "Which node outputs customer_id?", "options": {}}], result["ask"])
        self.assertIn("External gateway", result["scope"])

    def test_owned_modes_send_mode_node_and_edit_buffer(self):
        result = self.composer_script("""
$("#code-editor").value = "kind: transform\\n# unsaved";
submit("ask"); submit("build"); submit("edit");
renderAgentComposer();
console.log(JSON.stringify({ contexts: calls.ask.map(call => call.options.context), hidden: $("#agent-mode").hidden }));
""")
        ask, build, edit = result["contexts"]
        self.assertFalse(result["hidden"])
        self.assertEqual({"mode": "ask", "node_id": "transform.customer_ltv"}, ask)
        self.assertEqual("build", build["mode"])
        self.assertEqual({"path": "seeknal/transforms/customer_ltv.yml", "content": "kind: transform\n# unsaved"}, edit["editor"])

    def test_oversized_edit_buffer_is_explained_not_silently_refused(self):
        result = self.composer_script("""
$("#code-editor").value = "x".repeat(MAX_AI_BUFFER_BYTES + 1);
$("#agent-mode").value = "edit";
renderAgentComposer();
const hint = $("#agent-hint").textContent, scope = $("#agent-context").textContent, sendDisabled = $("#agent-send").disabled;
submit("edit");
console.log(JSON.stringify({ hint, scope, sendDisabled, ask: calls.ask.length, status: calls.status }));
""")
        self.assertIn("256 KB", result["hint"])
        self.assertIn("256 KB", result["scope"])
        self.assertTrue(result["sendDisabled"])
        self.assertEqual(0, result["ask"])

    def test_composer_rerenders_on_editor_input(self):
        listener = re.search(r'codeEditor\.addEventListener\("input", event => \{.*?\n  \}\);', APP, re.DOTALL)
        self.assertIsNotNone(listener)
        self.assertIn("renderAgentComposer();", listener.group(0))

    def test_sql_draft_requests_use_build_mode(self):
        self.assertRegex(function_source("sendSqlDraftRequest"), r'mode: "build"')

    def test_failed_turn_offers_drafts_it_wrote(self):
        finish = function_source("finishAgentSession")
        failed = finish[finish.index("} else {\n    state.agent.cancelled = false;"):]
        self.assertIn("session.draft_paths", failed)
        self.assertIn("renderAgentResults(", failed)


class EditorHistoryKeyChecks(unittest.TestCase):
    def test_redo_keys_use_studio_history_on_every_platform(self):
        result = run_node("""
const { editorHistoryKey } = require("./app.js");
const key = (key, mods = {}) => ({ key, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, isComposing: false, ...mods });
console.log(JSON.stringify({
  linux: [key("z", { ctrlKey: true }), key("Z", { ctrlKey: true, shiftKey: true }), key("y", { ctrlKey: true }), key("y", { metaKey: true }), key("z", { ctrlKey: true, altKey: true })].map(e => editorHistoryKey(e, false)),
  mac: [key("z", { metaKey: true }), key("z", { metaKey: true, shiftKey: true }), key("y", { metaKey: true }), key("z", { ctrlKey: true })].map(e => editorHistoryKey(e, true)),
}));
""")
        self.assertEqual(["undo", "redo", "redo", None, None], result["linux"])
        self.assertEqual(["undo", "redo", None, None], result["mac"])
        self.assertIn("editorHistoryKey(event, isMacPlatform(navigator))", APP)

    def test_announced_drafts_are_shown_in_the_turn(self):
        self.assertIn('if (kind === "draft_written")', function_source("appendAgentEvents"))


class SaveAndCloseChecks(unittest.TestCase):
    """Closing a dirty pipeline tab saves or applies only on the explicit button."""

    HARNESS = """
const calls = [];
const editor = { value: "changed", dispatchEvent() {}, focus() {} };
const dialog = { returnValue: "" };
const $ = selector => selector === "#editor-close-dialog" ? dialog : editor;
const state = { selectedFile: "seeknal/transforms/a.yml", dirty: true, originalContent: "orig",
  editorFlow: { kind: "active", phase: "dirty" }, editorPrepareGeneration: {} };
let nextAction = "dry-run";
const editorFlowAction = () => ({ action: nextAction });
const dryRunEditor = async options => calls.push(["dry-run", options]);
const applyPreparedEditor = async options => calls.push(["apply", options]);
const saveCurrentFile = async () => calls.push(["save"]);
const prepareEditorSnapshot = async () => calls.push(["prepare"]);
const closeEditorView = view => calls.push(["close", view]);
const nextRequestGeneration = () => {};
const createEditorHistory = () => ({});
const resetEditorFlow = () => {};
const updateEditorActions = () => {};
const markDirty = () => {};
const showError = error => calls.push(["error", String(error)]);
"""

    def test_only_the_save_and_close_button_saves_or_applies(self):
        script = self.HARNESS + function_source("finishEditorClose") + """
(async () => {
  const outcomes = {};
  for (const choice of ["", "cancel", "discard", "save"]) {
    for (const action of ["dry-run", "apply", "save"]) {
      calls.length = 0; dialog.returnValue = choice; nextAction = action; state.dirty = true;
      await finishEditorClose();
      outcomes[`${choice || "escape"}:${action}`] = calls.map(call => call[0]);
    }
  }
  console.log(JSON.stringify(outcomes));
})();
"""
        outcomes = run_node(script)
        for choice in ("escape", "cancel"):
            for action in ("dry-run", "apply", "save"):
                self.assertEqual([], outcomes[f"{choice}:{action}"], (choice, action))
        for action in ("dry-run", "apply", "save"):
            self.assertEqual(["close"], outcomes[f"discard:{action}"])
        self.assertEqual(["dry-run"], outcomes["save:dry-run"])
        self.assertEqual(["apply"], outcomes["save:apply"])
        self.assertEqual(["save"], outcomes["save:save"])

    def test_dry_run_chains_to_apply_only_when_started_by_save_and_close(self):
        # closeAfterSave: true is passed only from finishEditorClose after choice === "save".
        self.assertEqual(
            ["finishEditorClose", "finishEditorClose", "pollJob"],
            sorted(name for name, _body in self.functions_with("closeAfterSave: true")),
        )
        close = function_source("finishEditorClose")
        self.assertLess(close.index('if (choice !== "save") return;'), close.index("closeAfterSave: true"))
        # Footer and Cmd/Ctrl+S use the default, which never chains to apply.
        self.assertIn("else if (choice.action === \"dry-run\") await dryRunEditor();", function_source("runEditorFlowAction"))
        self.assertIn("async function dryRunEditor({ closeAfterSave = false } = {})", APP)
        poll = function_source("pollJob")
        self.assertIn("if (validation.closeAfterSave && exactEditor && state.editorFlow.phase === \"passed\")", poll)
        # The dialog cannot reuse an earlier choice.
        self.assertIn('dialog.returnValue = "";', function_source("closeEditorView"))

    @staticmethod
    def functions_with(text):
        for match in re.finditer(r"(?:async )?function (\w+)\(.*?\n}\n", APP, re.DOTALL):
            for _ in range(match.group(0).count(text)):
                yield match.group(1), match.group(0)


if __name__ == "__main__":
    unittest.main()
