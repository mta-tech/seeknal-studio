"""Configurable agent providers: settings, legacy configs, environment, probe."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

from agent_runtime import AgentRuntime, DEFAULT_CONFIG, OLLAMA_DEFAULT_BASE_URL, normalize_agent_config
from runtime_resolver import resolve_runtime

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = resolve_runtime()
if str(RUNTIME.sdk_root) not in sys.path:
    sys.path.insert(0, str(RUNTIME.sdk_root))

import agent_worker  # noqa: E402

SECRET = "sk-studio-test-secret-value-1234567890"

# Echoes the configured provider and model, like the real worker.
FAKE_WORKER = r'''
import hashlib,hmac,json,sys
init=json.loads(sys.stdin.readline())
config=init['config']; project=init['project_path']; nonce=init['nonce']; token=init['token']
fingerprint='__FINGERPRINT__'
proof=hmac.new(token.encode(),f"{nonce}\n{project}\n{fingerprint}".encode(),hashlib.sha256).hexdigest()
tools=['read_pipeline','search_pipelines','search_project_files','draft_node','write_draft','ask_user',
       'find_pipeline_nodes','focus_pipeline_node','propose_editor_edit']
print(json.dumps({'type':'hello','nonce':nonce,'project_path':project,'project_fingerprint':fingerprint,'proof':proof,
                  'provider':config['provider'],'model':config['model'],'model_verified':True,
                  'tool_calling_verified':True,'capabilities':{'draft_only':True,'tools':tools}}),flush=True)
for line in sys.stdin:
    pass
'''


class ProviderConfigValidationTests(unittest.TestCase):
    def test_valid_settings_for_each_provider(self):
        cases = {
            "sumopod": dict(DEFAULT_CONFIG),
            "openai": {"provider": "openai", "model": "gpt-4o", "base_url": "", "api_key_file": "~/openai-key"},
            "custom": {"provider": "openai", "model": "qwen2.5-coder", "base_url": "http://127.0.0.1:8000/v1/", "api_key_file": "~/k"},
            "anthropic": {"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "", "api_key_file": "~/k"},
            "anthropic-proxy": {"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "https://proxy.example/anthropic", "api_key_file": "~/k"},
            "google": {"provider": "google", "model": "gemini-2.5-flash", "base_url": "", "api_key_file": "~/k"},
            "ollama": {"provider": "ollama", "model": "llama3.1", "base_url": "", "api_key_file": "~/ignored"},
            "ollama-ipv6": {"provider": "ollama", "model": "llama3.1", "base_url": "http://[::1]:11434/v1", "api_key_file": ""},
        }
        normalized = {name: normalize_agent_config(config) for name, config in cases.items()}
        self.assertEqual(DEFAULT_CONFIG, normalized["sumopod"])
        self.assertEqual("http://127.0.0.1:8000/v1", normalized["custom"]["base_url"])
        self.assertEqual("", normalized["openai"]["base_url"])
        self.assertEqual(OLLAMA_DEFAULT_BASE_URL, normalized["ollama"]["base_url"])
        self.assertEqual("", normalized["ollama"]["api_key_file"])
        self.assertEqual("http://[::1]:11434/v1", normalized["ollama-ipv6"]["base_url"])

    def test_invalid_settings_are_rejected(self):
        base = dict(DEFAULT_CONFIG)
        cases = [
            ({"provider": "mistral"}, "provider must be one of"),
            ({"provider": None}, "provider must be one of"),
            ({"model": ""}, "model is required"),
            ({"model": "gpt\n4o"}, "printable"),
            ({"model": "m" * 201}, "200 characters"),
            ({"base_url": "ftp://ai.example/v1"}, "http:// or https://"),
            ({"base_url": "http://ai.example.com/v1"}, "https unless the host is this machine"),
            ({"base_url": "http://10.0.0.5:11434/v1"}, "https unless the host is this machine"),
            ({"base_url": "https://user:secret@ai.example/v1"}, "credentials"),
            ({"base_url": "https://ai.example/v1?key=secret"}, "credentials, a query"),
            ({"base_url": "https://ai.example:99999/v1"}, "port"),
            ({"base_url": "https://"}, "name a host"),
            ({"api_key_file": ""}, "API key file is required"),
            ({"provider": "google", "model": "gemini-2.5-flash", "base_url": "https://g.example"}, "does not take a base URL"),
            ({"provider": "ollama", "model": "llama3.1", "base_url": "http://ollama.lan:11434/v1"}, "https unless"),
        ]
        for change, message in cases:
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, message):
                    normalize_agent_config({**base, **change})


class ProviderRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        (self.project / "seeknal").mkdir(parents=True)
        (self.project / "seeknal_project.yml").write_text("name: providers\n")
        self.key = self.root / "provider-key"
        self.key.write_text(SECRET + "\n")
        os.chmod(self.key, stat.S_IRUSR | stat.S_IWUSR)
        self.config = self.root / "agent.json"
        from agent_runtime import _fingerprint
        self.worker = self.root / "worker.py"
        self.worker.write_text(FAKE_WORKER.replace("__FINGERPRINT__", _fingerprint(self.project)))
        self.runtime = self.make_runtime()

    def make_runtime(self) -> AgentRuntime:
        return AgentRuntime(self.project, Path(sys.executable), self.worker, signal_root=self.root, config_path=self.config)

    def tearDown(self):
        self.runtime.close()
        self.temp.cleanup()

    def test_legacy_sumopod_config_loads_unchanged(self):
        # Exactly what earlier Studio versions wrote for the pilot.
        legacy = {**DEFAULT_CONFIG, "api_key_file": str(self.key)}
        self.config.write_text(json.dumps(legacy, indent=2))
        os.chmod(self.config, 0o600)
        self.runtime.close()
        self.runtime = self.make_runtime()
        self.assertEqual(legacy, self.runtime.provider_identity())
        status = self.runtime.status()
        self.assertTrue(status["ready"], status)
        self.assertEqual(("openai", "deepseek-v4.1-flash:netra", "https://ai.sumopod.com/v1"),
                         (status["provider"], status["model"], status["base_url"]))

    def test_saved_config_with_invalid_provider_settings_fails_closed(self):
        self.config.write_text(json.dumps({**DEFAULT_CONFIG, "base_url": "http://ai.example/v1"}))
        os.chmod(self.config, 0o600)
        self.runtime.close()
        self.runtime = self.make_runtime()
        status = self.runtime.status()
        self.assertFalse(status["configured"])
        self.assertIn("saved agent configuration is invalid", status["error"])

    def test_switching_provider_drops_the_previous_provider_settings(self):
        self.runtime.configure({"api_key_file": str(self.key)})
        status = self.runtime.configure({"provider": "ollama", "model": "llama3.1"})
        self.assertTrue(status["ready"], status)
        self.assertEqual(
            {"provider": "ollama", "model": "llama3.1", "base_url": OLLAMA_DEFAULT_BASE_URL, "api_key_file": ""},
            json.loads(self.config.read_text()),
        )
        with self.assertRaisesRegex(ValueError, "API key file is required"):
            self.runtime.configure({"provider": "google", "model": "gemini-2.5-flash"})
        google = self.runtime.configure({"provider": "google", "model": "gemini-2.5-flash", "api_key_file": str(self.key)})
        self.assertEqual(("google", ""), (google["provider"], google["base_url"]))

    def test_key_file_must_be_private_regular_and_non_empty(self):
        link = self.root / "key-link"
        link.symlink_to(self.key)
        empty = self.root / "empty-key"
        empty.write_text("  \n")
        os.chmod(empty, 0o600)
        for path, message in ((link, "symlink"), (empty, "empty"), (self.root / "missing", "missing")):
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, message):
                self.runtime.configure({"provider": "anthropic", "model": "claude-sonnet-4-6", "api_key_file": str(path)})

    def test_key_value_never_appears_in_status_or_saved_config(self):
        configured = self.runtime.configure({"provider": "openai", "model": "gpt-4o", "base_url": "", "api_key_file": str(self.key)})
        responses = [configured, self.runtime.status(), self.runtime.peek_status(), self.runtime.provider_identity()]
        for response in responses:
            self.assertNotIn(SECRET, json.dumps(response))
        self.assertNotIn(SECRET, self.config.read_text())
        self.assertEqual(str(self.key.resolve()), configured["api_key_file"])


class ProviderEnvironmentTests(unittest.TestCase):
    POLLUTION = {
        "OPENAI_API_KEY": "stale-openai", "OPENAI_BASE_URL": "https://stale.example/v1",
        "ANTHROPIC_API_KEY": "stale-anthropic", "ANTHROPIC_BASE_URL": "https://stale.example",
        "GOOGLE_API_KEY": "stale-google", "GEMINI_API_KEY": "stale-gemini",
        "OLLAMA_BASE_URL": "http://localhost:1/v1", "SEEKNAL_ASK_OPENAI_BASE_URL": "https://stale.example/v1",
        "SEEKNAL_ASK_MODEL": "stale", "ATLAS_API_URL": "https://atlas.example",
    }

    def environment_for(self, config: dict, key: str) -> dict[str, str]:
        with mock.patch.dict(os.environ, self.POLLUTION):
            agent_worker._prepare_environment(config, key)
            return {
                name: value for name, value in os.environ.items()
                if name.startswith(("OPENAI_", "ANTHROPIC_", "OLLAMA_", "SEEKNAL_ASK_", "GOOGLE_", "GEMINI_", "ATLAS_"))
            }

    def test_only_the_selected_provider_settings_are_exposed(self):
        cases = {
            "sumopod": (DEFAULT_CONFIG, "k1", {
                "OPENAI_API_KEY": "k1", "OPENAI_BASE_URL": "https://ai.sumopod.com/v1",
                "SEEKNAL_ASK_OPENAI_BASE_URL": "https://ai.sumopod.com/v1",
            }),
            "openai": ({"provider": "openai", "model": "gpt-4o", "base_url": ""}, "k2", {"OPENAI_API_KEY": "k2"}),
            "anthropic": ({"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "https://proxy.example"}, "k3", {
                "ANTHROPIC_API_KEY": "k3", "ANTHROPIC_BASE_URL": "https://proxy.example",
                "SEEKNAL_ASK_ANTHROPIC_BASE_URL": "https://proxy.example",
            }),
            "google": ({"provider": "google", "model": "gemini-2.5-flash", "base_url": ""}, "k4", {"GOOGLE_API_KEY": "k4"}),
            "ollama": ({"provider": "ollama", "model": "llama3.1", "base_url": OLLAMA_DEFAULT_BASE_URL}, "", {
                "OLLAMA_BASE_URL": OLLAMA_DEFAULT_BASE_URL, "SEEKNAL_ASK_OLLAMA_URL": OLLAMA_DEFAULT_BASE_URL,
            }),
        }
        for name, (config, key, expected) in cases.items():
            with self.subTest(provider=name):
                environment = self.environment_for(config, key)
                self.assertEqual({
                    **expected,
                    "SEEKNAL_ASK_LLM_PROVIDER": config["provider"], "SEEKNAL_ASK_MODEL": config["model"],
                }, environment)


class ProviderProbeTests(unittest.TestCase):
    """The readiness probe runs a real pydantic-ai Agent against a scripted model."""

    config = {"provider": "openai", "model": "gpt-4o", "base_url": "https://ai.example/v1"}

    def test_probe_requires_the_studio_probe_tool_call(self):
        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        seen = []

        def calls_tool(messages, info):
            seen.append([tool.name for tool in info.output_tools])
            return ModelResponse(parts=[ToolCallPart("studio_probe", {"ready": True})])

        agent_worker.verify_provider(self.config, SECRET, model=FunctionModel(calls_tool))
        self.assertEqual([["studio_probe"]], seen)

        def answers_in_text(_messages, _info):
            return ModelResponse(parts=[TextPart("I am ready.")])

        with self.assertRaisesRegex(RuntimeError, "did not complete the required studio_probe tool call"):
            agent_worker.verify_provider(self.config, SECRET, model=FunctionModel(answers_in_text))

    def test_probe_accepts_the_test_model(self):
        from pydantic_ai.models.test import TestModel

        agent_worker.verify_provider(self.config, SECRET, model=TestModel())

    def test_probe_errors_are_sanitized(self):
        from pydantic_ai.exceptions import ModelHTTPError
        from pydantic_ai.models.function import FunctionModel

        def rejects(_messages, _info):
            raise ModelHTTPError(401, "gpt-4o", body={"message": f"Invalid key {SECRET}", "request": "full body"})

        def disconnects(_messages, _info):
            raise ConnectionError(f"reset while sending Authorization: Bearer {SECRET}")

        for model, expected in ((FunctionModel(rejects), "HTTP 401"), (FunctionModel(disconnects), "ConnectionError")):
            with self.subTest(expected=expected):
                with self.assertRaises(RuntimeError) as raised:
                    agent_worker.verify_provider(self.config, SECRET, model=model)
                message = str(raised.exception)
                self.assertIn(expected, message)
                self.assertNotIn(SECRET, message)
                self.assertNotIn("full body", message)
                self.assertIsNone(raised.exception.__cause__)

    def test_missing_provider_package_fails_before_any_request(self):
        config = {"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": ""}
        with mock.patch.object(agent_worker.importlib.util, "find_spec", return_value=None), \
                mock.patch.object(agent_worker, "_prepare_environment") as prepare:
            with self.assertRaisesRegex(RuntimeError, "needs the 'anthropic' Python package"):
                agent_worker.verify_provider(config, SECRET)
        prepare.assert_not_called()

    def test_model_list_is_a_soft_check_for_openai_compatible_endpoints(self):
        listing = {"data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}]}
        with mock.patch.object(agent_worker, "_request_json", return_value=listing):
            agent_worker._check_model_list(self.config, SECRET)
            with self.assertRaisesRegex(RuntimeError, "not offered"):
                agent_worker._check_model_list({**self.config, "model": "gpt-5"}, SECRET)
        for code in (404, 405, 500):
            with mock.patch.object(agent_worker, "_request_json", side_effect=agent_worker.ProviderHTTPError(code, "models")):
                agent_worker._check_model_list(self.config, SECRET)
        with mock.patch.object(agent_worker, "_request_json", side_effect=RuntimeError("provider returned an invalid JSON response")):
            agent_worker._check_model_list(self.config, SECRET)
        with mock.patch.object(agent_worker, "_request_json", side_effect=agent_worker.ProviderHTTPError(401, "models")):
            with self.assertRaisesRegex(RuntimeError, "rejected the API key"):
                agent_worker._check_model_list(self.config, SECRET)

    def test_worker_hello_reports_the_configured_provider(self):
        config = {"provider": "google", "model": "gemini-2.5-flash", "base_url": "", "api_key_file": "/unused"}
        lines = json.dumps({"project_path": str(ROOT / "demo"), "nonce": "n", "token": "t", "config": config}) + "\n"
        emitted = []
        self.addCleanup(agent_worker._INPUT_CLOSED.clear)
        with mock.patch.object(sys, "stdin", __import__("io").StringIO(lines)), \
                mock.patch.object(agent_worker, "_emit", emitted.append), \
                mock.patch.object(agent_worker, "_sdk_identity", return_value={}), \
                mock.patch.object(agent_worker, "_read_api_key", return_value=SECRET), \
                mock.patch.object(agent_worker, "verify_provider"), \
                mock.patch.object(agent_worker, "verify_effective_tools", return_value=[]):
            self.assertEqual(0, agent_worker.main())
        hello = emitted[0]
        self.assertEqual(("hello", "google", "gemini-2.5-flash"), (hello["type"], hello["provider"], hello["model"]))
        self.assertNotIn(SECRET, json.dumps(emitted))


if __name__ == "__main__":
    unittest.main()
