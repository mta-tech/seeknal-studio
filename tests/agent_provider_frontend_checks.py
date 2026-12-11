"""Frontend checks for the configurable AI provider form.

Run with: python3 tests/agent_provider_frontend_checks.py
"""

from pathlib import Path
import json
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "app.js").read_text()
HTML = (ROOT / "index.html").read_text()


def source(pattern: str) -> str:
    match = re.search(pattern, APP, re.DOTALL)
    if match is None:
        raise AssertionError(f"{pattern} not found in app.js")
    return match.group(0)


def function_source(name: str) -> str:
    return source(rf"(?:async )?function {name}\(.*?\n}}\n")


HARNESS = r"""
const elements = {};
const $ = selector => (elements[selector] ||= { value: "", hidden: false, placeholder: "", textContent: "" });
const state = { agent: {} };
"""


class AgentProviderFormChecks(unittest.TestCase):
    def run_node(self, body: str):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        script = HARNESS + source(r"const AGENT_PROVIDER_PRESETS = \{.*?\n\};\n") + source(r"const AGENT_PROVIDER_HELP = \{.*?\n\};\n")
        script += "".join(function_source(name) for name in (
            "agentPresetFor", "agentProviderLabel", "renderAgentProviderFields", "applyAgentPreset", "syncAgentForm", "agentConfigPayload",
        ))
        result = subprocess.run([node, "-e", script + body], capture_output=True, text=True, timeout=30, check=True)
        return json.loads(result.stdout)

    def test_form_offers_the_presets_with_no_default_provider(self):
        select = re.search(r'<select id="agent-preset">(.*?)</select>', HTML, re.DOTALL)
        self.assertIsNotNone(select)
        options = re.findall(r'<option value="([a-z]*)"(?: selected)?>([^<]+)</option>', select.group(1))
        self.assertEqual([
            ("", "Choose a provider…"), ("openai", "OpenAI"), ("anthropic", "Anthropic"),
            ("google", "Google Gemini"), ("ollama", "Ollama (local)"), ("custom", "Custom OpenAI-compatible"),
        ], options)
        self.assertIn('<option value="" selected>', select.group(1))
        for field in ("agent-model", "agent-base-url", "agent-key-path"):
            tag = re.search(rf'<input id="{field}"[^>]*>', HTML)
            self.assertIsNotNone(tag, field)
            self.assertNotIn("readonly", tag.group(0))
            self.assertIn('value=""', tag.group(0))  # nothing prefilled
        self.assertNotIn('id="agent-provider"', HTML)
        self.assertIn("Save &amp; verify", HTML)

    def test_save_sends_the_form_not_constants_and_never_a_key_value(self):
        configure = function_source("configureAgent")
        self.assertIn("agentConfigPayload()", configure)
        self.assertIn('if (!body.provider) throw new Error("Choose an AI provider");', configure)
        self.assertIn('api("/api/agent/config"', configure)
        payload = function_source("agentConfigPayload")
        self.assertEqual({"provider", "model", "base_url", "key_path"}, set(re.findall(r"^\s+(\w+)(?::|,)", payload, re.MULTILINE)) - {"return"})

    def test_presets_fill_fields_and_hide_what_a_provider_does_not_use(self):
        result = self.run_node("""
const out = {};
for (const preset of ["openai", "anthropic", "google", "ollama", "custom"]) {
  applyAgentPreset(preset);
  out[preset] = { payload: agentConfigPayload(), keyHidden: $("#agent-key-field").hidden, urlHidden: $("#agent-base-url-field").hidden };
}
console.log(JSON.stringify(out));
""")
        self.assertEqual({"provider": "openai", "model": "gpt-4o", "base_url": "",
                          "key_path": "~/.config/seeknal-studio/openai-api-key"}, result["openai"]["payload"])
        for preset in ("openai", "anthropic", "google", "custom"):
            self.assertTrue(result[preset]["payload"]["key_path"].startswith("~/.config/seeknal-studio/"), preset)
        self.assertEqual("anthropic", result["anthropic"]["payload"]["provider"])
        self.assertTrue(result["google"]["urlHidden"])
        self.assertEqual("", result["google"]["payload"]["base_url"])
        self.assertTrue(result["ollama"]["keyHidden"])
        self.assertEqual({"provider": "ollama", "model": "llama3.1", "base_url": "http://localhost:11434/v1", "key_path": ""},
                         result["ollama"]["payload"])
        self.assertEqual(("openai", ""), (result["custom"]["payload"]["provider"], result["custom"]["payload"]["model"]))
        self.assertFalse(result["custom"]["keyHidden"])

    def test_saved_settings_select_the_matching_preset_without_clobbering_edits(self):
        result = self.run_node("""
const presets = [
  { provider: "openai", base_url: "https://llm.example.com/v1/" },
  { provider: "openai", base_url: "" },
  { provider: "openai", base_url: "https://api.openai.com/v1" },
  { provider: "openai", base_url: "http://localhost:8000/v1" },
  { provider: "anthropic", base_url: "" }, { provider: "google" }, { provider: "ollama" }, { provider: "" },
].map(agentPresetFor);
state.agent = { provider: "anthropic", model: "claude-sonnet-4-6", base_url: "", api_key_file: "/home/me/anthropic-api-key" };
syncAgentForm();
const synced = agentConfigPayload();
$("#agent-model").value = "claude-opus-edit"; state.agent.formDirty = true;
state.agent.model = "claude-sonnet-4-6";
syncAgentForm();
console.log(JSON.stringify({ presets, synced, kept: $("#agent-model").value, label: agentProviderLabel(state.agent) }));
""")
        self.assertEqual(["custom", "openai", "openai", "custom", "anthropic", "google", "ollama", ""], result["presets"])
        self.assertEqual({"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "",
                          "key_path": "/home/me/anthropic-api-key"}, result["synced"])
        self.assertEqual("claude-opus-edit", result["kept"])
        self.assertEqual("Anthropic", result["label"])

    def test_retry_after_a_failed_status_keeps_the_custom_endpoint(self):
        # Reported trigger: the key file was chmod 644, so status came back
        # failed. An older status carried only provider+model; the form then
        # switched to OpenAI and Save sent the custom endpoint's key to api.openai.com.
        result = self.run_node("""
// The form as last saved: a custom OpenAI-compatible endpoint.
$("#agent-preset").value = "custom"; $("#agent-model").value = "example-model";
$("#agent-base-url").value = "https://llm.example.com/v1"; $("#agent-key-path").value = "~/.config/seeknal-studio/custom-api-key";
const saves = [];
state.agent = { state: "failed", provider: "openai", model: "example-model", error: "configured API key file permissions must be owner-only (chmod 600)" };
syncAgentForm();
saves.push({ preset: $("#agent-preset").value, label: agentProviderLabel(state.agent), payload: agentConfigPayload() });
// The fixed backend reports every saved setting even when failed.
state.agent = { ...state.agent, base_url: "https://llm.example.com/v1", api_key_file: "/Users/me/custom-api-key" };
syncAgentForm();
// The user runs chmod 600 and selects Save & verify.
saves.push({ preset: $("#agent-preset").value, label: agentProviderLabel(state.agent), payload: agentConfigPayload() });
console.log(JSON.stringify(saves));
""")
        for save in result:
            self.assertEqual("custom", save["preset"])
            self.assertEqual("openai", save["payload"]["provider"])
            self.assertEqual("https://llm.example.com/v1", save["payload"]["base_url"])
        self.assertEqual("OpenAI-compatible", result[0]["label"])
        self.assertEqual("~/.config/seeknal-studio/custom-api-key", result[0]["payload"]["key_path"])
        self.assertEqual("/Users/me/custom-api-key", result[1]["payload"]["key_path"])

    def test_a_failed_save_rereads_the_agent_status(self):
        configure = function_source("configureAgent")
        failure = configure[configure.index("} catch (error) {"):]
        self.assertIn("setupError: error.message", failure)
        self.assertIn("startAgentReadinessWatch();", failure)
        self.assertIn("Settings not saved: ${state.agent.setupError}", function_source("renderAgentStatus"))

    def run_failed_save(self, statuses, error_code=None):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        functions = "".join(function_source(name) for name in (
            "normalizeAgentStatus", "agentIsReady", "agentIsConfiguring", "startAgentReadinessWatch",
            "pollAgentReadiness", "configureAgent", "agentPresetFor", "agentConfigPayload",
            "syncAgentForm", "renderAgentProviderFields",
        ))
        script = (HARNESS + source(r"const AGENT_PROVIDER_PRESETS = \{.*?\n\};\n")
                  + source(r"const AGENT_PROVIDER_HELP = \{.*?\n\};\n") + functions + r"""
const statuses = """ + json.dumps(statuses) + r""";
const errorCode = """ + json.dumps(error_code) + r""";
const calls = [], readyLog = [];
$("#agent-preset").value = "custom"; $("#agent-model").value = "example-model";
$("#agent-base-url").value = "https://llm.example.com/v1"; $("#agent-key-path").value = "~/new-key";
const ready = { mode: "owned", configured: true, ready: true, healthy: true, project_verified: true, project_path: "/p",
  capabilities: { draft_only: true }, state: "ready", provider: "openai", model: "example-model", base_url: "https://llm.example.com/v1" };
state.project = { project_path: "/p" };
state.agent = { ...ready, readinessGeneration: 0 };
globalThis.setTimeout = fn => { Promise.resolve().then(fn); return 0; };
globalThis.clearTimeout = () => {};
const setStatus = () => {};
const renderAgentStatus = () => { readyLog.push(agentIsReady()); syncAgentForm(); };
const api = async (path, options) => {
  calls.push(path);
  if (path === "/api/agent/config") {
    throw Object.assign(new Error("Anthropic rejected the readiness probe (HTTP 401)"), { status: 400, payload: { error_code: errorCode } });
  }
  return statuses.shift();
};
(async () => {
  await configureAgent();
  const afterSave = { ready: agentIsReady(), setupError: state.agent.setupError };
  for (let i = 0; i < 20; i += 1) await new Promise(resolve => Promise.resolve().then(resolve));
  console.log(JSON.stringify({ afterSave, calls, final: { ready: agentIsReady(), state: state.agent.state, setupError: state.agent.setupError },
    form: { preset: $("#agent-preset").value, model: $("#agent-model").value } }));
})();
""")
        result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True)
        return json.loads(result.stdout)

    def test_failed_save_while_ready_rereads_status_until_the_restore_finishes(self):
        restoring = {"configured": True, "ready": False, "healthy": False, "project_verified": False, "state": "configuring",
                     "message": "Restoring the previous agent settings", "provider": "openai", "model": "example-model",
                     "base_url": "https://llm.example.com/v1"}
        restored = {"configured": True, "ready": True, "healthy": True, "project_verified": True, "project_path": "/p",
                    "capabilities": {"draft_only": True}, "state": "ready", "provider": "openai",
                    "model": "example-model", "base_url": "https://llm.example.com/v1"}
        result = self.run_failed_save([restoring, restored])
        self.assertFalse(result["afterSave"]["ready"])  # no asks while the worker is restarted
        self.assertIn("HTTP 401", result["afterSave"]["setupError"])
        self.assertEqual(["/api/agent/config", "/api/agent/status", "/api/agent/status"], result["calls"])
        self.assertEqual({"ready": True, "state": "ready", "setupError": None}, result["final"])

        failed = {**restoring, "state": "failed", "error": "configured API key file is missing or unsafe"}
        result = self.run_failed_save([restoring, failed])
        self.assertEqual({"ready": False, "state": "failed", "setupError": None}, result["final"])

    def test_rejected_input_keeps_the_note_while_the_agent_stays_ready(self):
        ready = {"configured": True, "ready": True, "healthy": True, "project_verified": True, "project_path": "/p",
                 "capabilities": {"draft_only": True}, "state": "ready", "provider": "openai",
                 "model": "example-model", "base_url": "https://llm.example.com/v1"}
        result = self.run_failed_save([ready])
        self.assertEqual(["/api/agent/config", "/api/agent/status"], result["calls"])
        self.assertTrue(result["final"]["ready"])
        self.assertIn("HTTP 401", result["final"]["setupError"])

    def test_saved_but_not_ready_shows_the_saved_settings(self):
        # Saved and verified, then not ready (the project changed during the
        # probe): the form must show the new provider, not revert to the old.
        saved = {"configured": True, "ready": False, "healthy": True, "project_verified": False, "state": "not_ready",
                 "provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "",
                 "api_key_file": "/home/user/.config/seeknal-studio/anthropic-api-key"}
        result = self.run_failed_save([saved], error_code="agent_saved_not_ready")
        self.assertEqual(["/api/agent/config", "/api/agent/status"], result["calls"])
        self.assertIsNone(result["final"]["setupError"])
        self.assertEqual("failed", result["final"]["state"])
        self.assertEqual({"preset": "anthropic", "model": "claude-sonnet-4-6"}, result["form"])

    def test_fresh_install_asks_for_a_provider_and_does_not_poll(self):
        status = function_source("renderAgentStatus")
        self.assertIn('state.agent.state === "not_configured"', status)
        self.assertIn("Choose an AI provider", status)
        self.assertIn('if (state.agent.state === "not_configured") return;', function_source("pollAgentReadiness"))
        self.assertIn('!["failed", "not_configured"].includes(state.agent.state)', function_source("initialize"))
        result = self.run_node("""
state.agent = { state: "not_configured", provider: "", model: "", base_url: "", api_key_file: "" };
syncAgentForm();
renderAgentProviderFields("");
console.log(JSON.stringify({ preset: $("#agent-preset").value, payload: agentConfigPayload(), help: $("#agent-provider-help").textContent, label: agentProviderLabel(state.agent) }));
""")
        self.assertEqual("", result["payload"]["provider"])
        self.assertIn("probes nothing until you save", result["help"])
        self.assertEqual("No provider", result["label"])

    def test_agent_panel_shows_the_active_provider_and_model(self):
        status = function_source("renderAgentStatus")
        self.assertIn('$("#agent-session-label").textContent = ready ? `${agentProviderLabel(state.agent)} · ${state.agent.model} · draft only`', status)
        self.assertIn("syncAgentForm();", status)
        self.assertNotIn('"example-model"', status)


if __name__ == "__main__":
    unittest.main()
