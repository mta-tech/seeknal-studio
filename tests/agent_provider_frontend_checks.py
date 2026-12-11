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

    def test_form_offers_the_six_presets_and_editable_fields(self):
        select = re.search(r'<select id="agent-preset">(.*?)</select>', HTML, re.DOTALL)
        self.assertIsNotNone(select)
        options = re.findall(r'<option value="([a-z]+)">([^<]+)</option>', select.group(1))
        self.assertEqual([
            ("sumopod", "Sumopod (MTA)"), ("openai", "OpenAI"), ("anthropic", "Anthropic"),
            ("google", "Google Gemini"), ("ollama", "Ollama (local)"), ("custom", "Custom OpenAI-compatible"),
        ], options)
        for field in ("agent-model", "agent-base-url", "agent-key-path"):
            tag = re.search(rf'<input id="{field}"[^>]*>', HTML)
            self.assertIsNotNone(tag, field)
            self.assertNotIn("readonly", tag.group(0))
        self.assertNotIn('id="agent-provider"', HTML)
        self.assertIn("Save &amp; verify", HTML)

    def test_save_sends_the_form_not_constants_and_never_a_key_value(self):
        configure = function_source("configureAgent")
        self.assertIn("agentConfigPayload()", configure)
        self.assertNotIn("deepseek", configure)
        self.assertNotIn("sumopod", configure)
        self.assertIn('api("/api/agent/config"', configure)
        payload = function_source("agentConfigPayload")
        self.assertEqual({"provider", "model", "base_url", "key_path"}, set(re.findall(r"^\s+(\w+)(?::|,)", payload, re.MULTILINE)) - {"return"})

    def test_presets_fill_fields_and_hide_what_a_provider_does_not_use(self):
        result = self.run_node("""
const out = {};
for (const preset of ["sumopod", "openai", "anthropic", "google", "ollama", "custom"]) {
  applyAgentPreset(preset);
  out[preset] = { payload: agentConfigPayload(), keyHidden: $("#agent-key-field").hidden, urlHidden: $("#agent-base-url-field").hidden };
}
console.log(JSON.stringify(out));
""")
        self.assertEqual({"provider": "openai", "model": "deepseek-v4.1-flash:netra", "base_url": "https://ai.sumopod.com/v1",
                          "key_path": "~/sumopod-ai-api-key"}, result["sumopod"]["payload"])
        self.assertEqual("", result["openai"]["payload"]["base_url"])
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
  { provider: "openai", base_url: "https://ai.sumopod.com/v1/" },
  { provider: "openai", base_url: "" },
  { provider: "openai", base_url: "https://api.openai.com/v1" },
  { provider: "openai", base_url: "http://localhost:8000/v1" },
  { provider: "anthropic", base_url: "" }, { provider: "google" }, { provider: "ollama" },
].map(agentPresetFor);
state.agent = { provider: "anthropic", model: "claude-sonnet-4-6", base_url: "", api_key_file: "/home/me/anthropic-api-key" };
syncAgentForm();
const synced = agentConfigPayload();
$("#agent-model").value = "claude-opus-edit"; state.agent.formDirty = true;
state.agent.model = "claude-sonnet-4-6";
syncAgentForm();
console.log(JSON.stringify({ presets, synced, kept: $("#agent-model").value, label: agentProviderLabel(state.agent) }));
""")
        self.assertEqual(["sumopod", "openai", "openai", "custom", "anthropic", "google", "ollama"], result["presets"])
        self.assertEqual({"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "",
                          "key_path": "/home/me/anthropic-api-key"}, result["synced"])
        self.assertEqual("claude-opus-edit", result["kept"])
        self.assertEqual("Anthropic", result["label"])

    def test_retry_after_a_failed_status_keeps_the_sumopod_endpoint(self):
        # Reported trigger: the key file was chmod 644, so status came back
        # failed. An older status carried only provider+model; the form then
        # switched to OpenAI and Save sent the Sumopod key to api.openai.com.
        result = self.run_node("""
// index.html's initial form values: the Sumopod preset.
$("#agent-preset").value = "sumopod"; $("#agent-model").value = "deepseek-v4.1-flash:netra";
$("#agent-base-url").value = "https://ai.sumopod.com/v1"; $("#agent-key-path").value = "~/sumopod-ai-api-key";
const saves = [];
state.agent = { state: "failed", provider: "openai", model: "deepseek-v4.1-flash:netra", error: "configured API key file permissions must be owner-only (chmod 600)" };
syncAgentForm();
saves.push({ preset: $("#agent-preset").value, label: agentProviderLabel(state.agent), payload: agentConfigPayload() });
// The fixed backend reports every saved setting even when failed.
state.agent = { ...state.agent, base_url: "https://ai.sumopod.com/v1", api_key_file: "/Users/me/sumopod-ai-api-key" };
syncAgentForm();
// The user runs chmod 600 and selects Save & verify.
saves.push({ preset: $("#agent-preset").value, label: agentProviderLabel(state.agent), payload: agentConfigPayload() });
console.log(JSON.stringify(saves));
""")
        for save in result:
            self.assertEqual("sumopod", save["preset"])
            self.assertEqual("openai", save["payload"]["provider"])
            self.assertEqual("https://ai.sumopod.com/v1", save["payload"]["base_url"])
        self.assertEqual("OpenAI-compatible", result[0]["label"])
        self.assertEqual("~/sumopod-ai-api-key", result[0]["payload"]["key_path"])
        self.assertEqual("/Users/me/sumopod-ai-api-key", result[1]["payload"]["key_path"])

    def test_a_failed_save_does_not_mark_the_running_agent_failed(self):
        configure = function_source("configureAgent")
        failure = configure[configure.index("} catch (error) {"):]
        self.assertNotIn('state: "failed"', failure)
        self.assertNotIn("ready: false", failure)
        self.assertIn("state.agent.setupError = error.message;", failure)
        self.assertIn("startAgentReadinessWatch();", failure)
        self.assertIn("Settings not saved: ${state.agent.setupError}", function_source("renderAgentStatus"))

    def test_agent_panel_shows_the_active_provider_and_model(self):
        status = function_source("renderAgentStatus")
        self.assertIn('$("#agent-session-label").textContent = ready ? `${agentProviderLabel(state.agent)} · ${state.agent.model} · draft only`', status)
        self.assertIn("syncAgentForm();", status)
        self.assertNotIn('"deepseek-v4.1-flash:netra"', status)


if __name__ == "__main__":
    unittest.main()
