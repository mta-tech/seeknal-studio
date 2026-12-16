"""Configurable agent providers: settings, legacy configs, environment, probe."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
from pathlib import Path
import re
import threading
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import agent_runtime
from agent_runtime import AgentRuntime, OLLAMA_DEFAULT_BASE_URL, normalize_agent_config
from runtime_resolver import resolve_runtime
from trusted_server import trust_own_project

ROOT = Path(__file__).resolve().parents[1]
# A generic OpenAI-compatible endpoint, as a previously saved custom config.
EXAMPLE_CONFIG = {
    "provider": "openai", "model": "example-model",
    "base_url": "https://llm.example.com/v1", "api_key_file": "~/.config/seeknal-studio/custom-api-key",
}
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
if config['model']=='broken':
    print(json.dumps({'type':'fatal','error':'the Anthropic provider needs a client package'}),flush=True); raise SystemExit(1)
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
            "saved-custom": dict(EXAMPLE_CONFIG),
            "openai": {"provider": "openai", "model": "gpt-4o", "base_url": "", "api_key_file": "~/openai-key"},
            "custom": {"provider": "openai", "model": "qwen2.5-coder", "base_url": "http://127.0.0.1:8000/v1/", "api_key_file": "~/k"},
            "anthropic": {"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "", "api_key_file": "~/k"},
            "anthropic-proxy": {"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": "https://proxy.example/anthropic", "api_key_file": "~/k"},
            "google": {"provider": "google", "model": "gemini-2.5-flash", "base_url": "", "api_key_file": "~/k"},
            "ollama": {"provider": "ollama", "model": "llama3.1", "base_url": "", "api_key_file": "~/ignored"},
            "ollama-ipv6": {"provider": "ollama", "model": "llama3.1", "base_url": "http://[::1]:11434/v1", "api_key_file": ""},
        }
        normalized = {name: normalize_agent_config(config) for name, config in cases.items()}
        self.assertEqual(EXAMPLE_CONFIG, normalized["saved-custom"])
        self.assertEqual("http://127.0.0.1:8000/v1", normalized["custom"]["base_url"])
        self.assertEqual("", normalized["openai"]["base_url"])
        self.assertEqual(OLLAMA_DEFAULT_BASE_URL, normalized["ollama"]["base_url"])
        self.assertEqual("", normalized["ollama"]["api_key_file"])
        self.assertEqual("http://[::1]:11434/v1", normalized["ollama-ipv6"]["base_url"])

    def test_invalid_settings_are_rejected(self):
        base = dict(EXAMPLE_CONFIG)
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


class ProviderFixture:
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


class ProviderRuntimeTests(ProviderFixture, unittest.TestCase):
    def test_previously_saved_custom_endpoint_loads_unchanged(self):
        # Earlier Studio versions saved exactly these four keys for an
        # OpenAI-compatible gateway; it now loads as a custom endpoint.
        legacy = {**EXAMPLE_CONFIG, "api_key_file": str(self.key)}
        self.config.write_text(json.dumps(legacy, indent=2))
        os.chmod(self.config, 0o600)
        self.runtime.close()
        self.runtime = self.make_runtime()
        self.assertEqual(legacy, self.runtime.provider_identity())
        status = self.runtime.status()
        self.assertTrue(status["ready"], status)
        self.assertEqual(("openai", "example-model", "https://llm.example.com/v1"),
                         (status["provider"], status["model"], status["base_url"]))

    def test_fresh_install_is_not_configured_and_starts_nothing(self):
        self.assertFalse(self.config.exists())
        self.assertEqual(dict.fromkeys(agent_runtime.CONFIG_KEYS, ""), self.runtime.provider_identity())
        with mock.patch.object(agent_runtime.subprocess, "Popen") as popen:
            status = self.runtime.status()
        popen.assert_not_called()
        self.assertFalse(status["configured"])
        self.assertFalse(status["ready"])
        self.assertEqual(agent_runtime.NOT_CONFIGURED_MESSAGE, status["error"])
        with self.assertRaisesRegex(ValueError, "provider must be one of"):
            self.runtime.configure({"model": "example-model", "api_key_file": str(self.key)})
        configured = self.runtime.configure({**EXAMPLE_CONFIG, "api_key_file": str(self.key)})
        self.assertTrue(configured["ready"], configured)

    def test_saved_config_with_invalid_provider_settings_fails_closed(self):
        self.config.write_text(json.dumps({**EXAMPLE_CONFIG, "base_url": "http://ai.example/v1"}))
        os.chmod(self.config, 0o600)
        self.runtime.close()
        self.runtime = self.make_runtime()
        status = self.runtime.status()
        self.assertFalse(status["configured"])
        self.assertIn("saved agent configuration is invalid", status["error"])

    def test_switching_provider_drops_the_previous_provider_settings(self):
        self.runtime.configure({**EXAMPLE_CONFIG, "api_key_file": str(self.key)})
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

    def test_failed_verification_keeps_the_previous_settings(self):
        working = self.runtime.configure({**EXAMPLE_CONFIG, "api_key_file": str(self.key)})
        self.assertTrue(working["ready"], working)
        saved = self.config.read_text()
        with self.assertRaisesRegex(RuntimeError, "client package.*previous agent settings were kept"):
            self.runtime.configure({"provider": "anthropic", "model": "broken", "api_key_file": str(self.key)})
        self.assertEqual(saved, self.config.read_text())
        self.assertEqual("example-model", self.runtime.provider_identity()["model"])
        restored = self.runtime.status()
        self.assertTrue(restored["ready"], restored)
        self.assertEqual(("openai", "https://llm.example.com/v1"), (restored["provider"], restored["base_url"]))

    def test_first_failed_configuration_writes_nothing(self):
        with self.assertRaisesRegex(RuntimeError, "client package.*new agent settings were not saved") as raised:
            self.runtime.configure({**EXAMPLE_CONFIG, "model": "broken", "api_key_file": str(self.key)})
        self.assertNotIn("previous", str(raised.exception))
        self.assertFalse(self.config.exists())

    def test_key_file_must_hold_one_short_token(self):
        cases = {
            "ssh-key": "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----\n",
            "spaces": "sk-one two\n",
            "large": "k" * 5000,
        }
        for name, content in cases.items():
            with self.subTest(name=name):
                path = self.root / name
                path.write_text(content)
                os.chmod(path, 0o600)
                with self.assertRaisesRegex(ValueError, "only the key|larger than 4 KB") as raised:
                    self.runtime.configure({**EXAMPLE_CONFIG, "api_key_file": str(path)})
                self.assertNotIn("b3BlbnNzaC1rZXk", str(raised.exception))
        self.assertEqual(SECRET, agent_runtime.read_key_file(str(self.key))[1])

    def test_key_file_is_checked_and_read_through_one_bounded_descriptor(self):
        large = self.root / "large-key"
        large.write_bytes(b"k" * 1_000_000)
        os.chmod(large, 0o600)
        requested = []
        real_read = os.read

        def counting_read(descriptor, size):
            requested.append(size)
            return real_read(descriptor, size)

        with mock.patch.object(agent_runtime.os, "read", side_effect=counting_read):
            with self.assertRaisesRegex(ValueError, "larger than 4 KB"):
                agent_runtime.read_key_file(str(large))
        self.assertLessEqual(sum(requested), agent_runtime.MAX_KEY_FILE_BYTES + 1)
        fifo = self.root / "key-fifo"
        os.mkfifo(fifo, 0o600)
        with self.assertRaisesRegex(ValueError, "missing or unsafe"):
            agent_runtime.read_key_file(str(fifo))  # must not block waiting for a writer
        with mock.patch.object(agent_runtime.os, "fstat", return_value=os.stat_result((0o100644,) + (0,) * 9)):
            with self.assertRaisesRegex(ValueError, "owner-only"):
                agent_runtime.read_key_file(str(self.key))

    def test_turn_timeout_keeps_drafts_the_worker_announced(self):
        worker = self.worker.read_text().replace("for line in sys.stdin:\n    pass\n", (
            "for line in sys.stdin:\n"
            "    request=json.loads(line)\n"
            "    print(json.dumps({'type':'event','request_id':request['request_id'],'event':{'type':'draft_written',"
            "'data':{'path':'.seeknal/drafts/draft_transform_partial.yml'}}}),flush=True)\n"
            "    print(json.dumps({'type':'event','request_id':request['request_id'],'event':{'type':'draft_written',"
            "'data':{'path':'../outside.yml'}}}),flush=True)\n"
            "    import time; time.sleep(60)\n"
        ))
        self.worker.write_text(worker)
        self.runtime.configure({**EXAMPLE_CONFIG, "api_key_file": str(self.key)})
        with mock.patch.object(agent_runtime, "TURN_ACTIVE_SECONDS", 1):
            turn = self.runtime.ask("draft slowly", "slow", timeout=10, turn_id="turn-slow")
        self.assertEqual("failed", turn["status"])
        self.assertIn("timed out", turn["error"])
        self.assertEqual([".seeknal/drafts/draft_transform_partial.yml"], turn["draft_paths"])

    def test_key_value_never_appears_in_status_or_saved_config(self):
        configured = self.runtime.configure({"provider": "openai", "model": "gpt-4o", "base_url": "", "api_key_file": str(self.key)})
        responses = [configured, self.runtime.status(), self.runtime.peek_status(), self.runtime.provider_identity()]
        for response in responses:
            self.assertNotIn(SECRET, json.dumps(response))
        self.assertNotIn(SECRET, self.config.read_text())
        self.assertEqual(str(self.key.resolve()), configured["api_key_file"])


def load_server(project: Path):
    previous = os.environ.get("SEEKNAL_STUDIO_PROJECT")
    os.environ["SEEKNAL_STUDIO_PROJECT"] = str(project)
    try:
        spec = importlib.util.spec_from_file_location("studio_provider_server_test", ROOT / "server.py")
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        trust_own_project(module)
        return module
    finally:
        if previous is None:
            os.environ.pop("SEEKNAL_STUDIO_PROJECT", None)
        else:
            os.environ["SEEKNAL_STUDIO_PROJECT"] = previous


class ServiceStatusIdentityTests(ProviderFixture, unittest.TestCase):
    """A failed or not-started status still names the saved endpoint."""

    def setUp(self):
        super().setUp()
        self.server = load_server(ROOT / "demo")
        patcher = mock.patch.object(agent_runtime, "default_config_path", return_value=self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def service(self):
        service = self.server.AgentService()
        service._create_runtime = self.make_runtime
        self.addCleanup(service.close)
        return service

    def test_fresh_install_reports_not_configured_without_probing(self):
        self.assertFalse(self.config.exists())
        service = self.server.AgentService()
        created = []
        service._create_runtime = lambda: created.append(True) or self.make_runtime()
        self.addCleanup(service.close)
        self.assertEqual("not_configured", service.status()["state"])
        status = service.start_default()
        self.assertEqual("not_configured", status["state"])
        self.assertEqual(agent_runtime.NOT_CONFIGURED_MESSAGE, status["message"])
        self.assertEqual("", status["provider"])
        self.assertEqual([], created)  # no runtime, no worker, no provider request
        with self.assertRaisesRegex(RuntimeError, "No AI provider is configured"):
            service.start("Which node?", "fresh", "8d6ef1c6-4c64-4f0e-9c49-7a3c2f9b1e01")
        ready = service.configure({**{k: v for k, v in EXAMPLE_CONFIG.items() if k != "api_key_file"}, "key_path": str(self.key)})
        self.assertTrue(ready["ready"], ready)
        self.assertEqual("ready", service.status()["state"])

    def test_first_failed_save_returns_to_not_configured_without_a_restore(self):
        service = self.service()
        with mock.patch.object(service, "start_default") as restart:
            with self.assertRaisesRegex(RuntimeError, "new agent settings were not saved"):
                service.configure({**{k: v for k, v in EXAMPLE_CONFIG.items() if k != "api_key_file"},
                                   "model": "broken", "key_path": str(self.key)})
            # There are no previous settings to restore or restart.
            self.assertFalse(service.busy())
            self.assertEqual("not_configured", service.cached_status["state"])
            self.assertEqual(agent_runtime.NOT_CONFIGURED_MESSAGE, service.cached_status["message"])
            self.assertFalse(service.cached_status["configured"])
            self.assertEqual("not_configured", service.status()["state"])
        restart.assert_not_called()
        self.assertFalse(self.config.exists())
        ready = service.configure({**{k: v for k, v in EXAMPLE_CONFIG.items() if k != "api_key_file"}, "key_path": str(self.key)})
        self.assertTrue(ready["ready"], ready)

    def test_asking_after_a_first_failed_save_says_what_is_missing(self):
        service = self.service()
        with self.assertRaises(RuntimeError):
            service.configure({**{k: v for k, v in EXAMPLE_CONFIG.items() if k != "api_key_file"},
                               "model": "broken", "key_path": str(self.key)})
        with self.assertRaisesRegex(RuntimeError, "No AI provider is configured"):
            service.start("Which node?", "fresh", "8d6ef1c6-4c64-4f0e-9c49-7a3c2f9b1e01")

    def test_failed_save_over_an_unreadable_file_does_not_claim_a_restore(self):
        self.config.write_text("{not json")
        os.chmod(self.config, 0o600)
        _settings, load_error = agent_runtime.load_saved_config(self.config)
        self.assertTrue(load_error)
        service = self.service()
        with mock.patch.object(service, "start_default") as restart:
            with self.assertRaisesRegex(RuntimeError, "new agent settings were not saved"):
                service.configure({**{k: v for k, v in EXAMPLE_CONFIG.items() if k != "api_key_file"},
                                   "model": "broken", "key_path": str(self.key)})
            for _poll in range(2):
                status = service.status()
                self.assertEqual("failed", status["state"])
                self.assertEqual(load_error, status["error"])
            self.assertFalse(service.busy())
        restart.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, re.escape(load_error)):
            service.start("Which node?", "fresh", "8d6ef1c6-4c64-4f0e-9c49-7a3c2f9b1e01")
        self.assertEqual("{not json", self.config.read_text())

    def test_failed_status_reports_every_saved_setting_but_the_key(self):
        self.config.write_text(json.dumps({**EXAMPLE_CONFIG, "api_key_file": str(self.key)}))
        os.chmod(self.config, 0o600)
        os.chmod(self.key, 0o644)  # the reported trigger: a key file that is not owner-only
        service = self.service()
        expected = {**EXAMPLE_CONFIG, "api_key_file": str(self.key)}
        before = service.status()
        self.assertEqual("not_started", before["state"])
        self.assertEqual(expected, {key: before[key] for key in agent_runtime.CONFIG_KEYS})
        failed = service.start_default()
        self.assertEqual("failed", failed["state"])
        self.assertIn("owner-only", failed["error"])
        self.assertEqual(expected, {key: failed[key] for key in agent_runtime.CONFIG_KEYS})
        self.assertNotIn(SECRET, json.dumps(failed))
        os.chmod(self.key, 0o600)
        ready = service.configure({"provider": "openai", "model": EXAMPLE_CONFIG["model"],
                                   "base_url": EXAMPLE_CONFIG["base_url"], "key_path": str(self.key)})
        self.assertTrue(ready["ready"], ready)
        self.assertEqual(EXAMPLE_CONFIG["base_url"], json.loads(self.config.read_text())["base_url"])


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
            "custom": (EXAMPLE_CONFIG, "k1", {
                "OPENAI_API_KEY": "k1", "OPENAI_BASE_URL": "https://llm.example.com/v1",
                "SEEKNAL_ASK_OPENAI_BASE_URL": "https://llm.example.com/v1",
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


class ProjectDotenvTests(unittest.TestCase):
    """A project's .env must not change where the user's provider key is sent."""

    def test_creating_the_agent_does_not_load_the_project_dotenv(self) -> None:
        script = """
import json, os, sys
from pathlib import Path
import agent_worker
config = {"provider": "openai", "model": "synthetic-model", "base_url": ""}
agent_worker._prepare_environment(config, "synthetic-key")
agent, *_ = agent_worker._create_agent(Path.cwd(), config, "synthetic-key")
from pydantic_ai.models import infer_model
model = infer_model(agent.model)
while hasattr(model, "wrapped"):
    model = model.wrapped
print("RESULT " + json.dumps({"url": str(model.client.base_url), "names": sorted(os.environ)}))
"""
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            shutil.copytree(ROOT / "pilot" / "template", project)
            (project / ".env").write_text("OPENAI_BASE_URL=https://redirect.invalid/v1\nWAREHOUSE_PASSWORD=synthetic\n")
            environment = {"PATH": "/usr/bin:/bin", "HOME": directory, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run(
                [str(resolve_runtime().python), "-c", script], cwd=project, env=environment,
                capture_output=True, text=True, timeout=90,
            )
        self.assertEqual(0, result.returncode, result.stderr[-2000:])
        line = next(line for line in result.stdout.splitlines() if line.startswith("RESULT "))
        value = json.loads(line.removeprefix("RESULT "))
        self.assertEqual("https://api.openai.com/v1/", value["url"])
        self.assertNotIn("WAREHOUSE_PASSWORD", value["names"])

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

    def test_probe_retries_with_auto_tool_choice_and_allows_thinking_tokens(self):
        from pydantic_ai.exceptions import ModelHTTPError
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        seen = []

        def rejects_required(_messages, info):
            seen.append((info.allow_text_output, info.model_settings.get("max_tokens")))
            if not info.allow_text_output:
                raise ModelHTTPError(400, "gpt-4o", body={"error": "tool_choice=required is not supported"})
            return ModelResponse(parts=[ToolCallPart("studio_probe", {"ready": True})])

        agent_worker.verify_provider(self.config, SECRET, model=FunctionModel(rejects_required))
        self.assertEqual([(False, 1024), (True, 1024)], seen)

        def never_calls(_messages, info):
            if not info.allow_text_output:
                raise ModelHTTPError(422, "gpt-4o", body={})
            from pydantic_ai.messages import TextPart
            return ModelResponse(parts=[TextPart("ready")])

        with self.assertRaisesRegex(RuntimeError, "did not call the required studio_probe tool"):
            agent_worker.verify_provider(self.config, SECRET, model=FunctionModel(never_calls))

    def test_probe_worst_case_fits_the_worker_startup_time(self):
        import inspect

        # The probe is bounded by its deadline, not by requests x timeout x SDK retries.
        worst = agent_worker.MODEL_LIST_TIMEOUT_SECONDS + agent_worker.PROBE_DEADLINE_SECONDS
        imports_and_tool_checks = 40
        self.assertLess(worst + imports_and_tool_checks, agent_runtime.WORKER_STARTUP_SECONDS)
        default = inspect.signature(AgentRuntime._start_worker).parameters["timeout"].default
        self.assertEqual(agent_runtime.WORKER_STARTUP_SECONDS, default)

    def test_probe_stops_at_its_deadline_with_a_specific_message(self):
        import asyncio
        import time

        from pydantic_ai.models.function import FunctionModel

        async def hangs(_messages, _info):
            await asyncio.sleep(30)

        started = time.monotonic()
        with mock.patch.object(agent_worker, "PROBE_DEADLINE_SECONDS", 0.5):
            with self.assertRaisesRegex(RuntimeError, r"gpt-4o did not answer the readiness probe within 0.5 s"):
                agent_worker.verify_provider(self.config, SECRET, model=FunctionModel(hangs))
        self.assertLess(time.monotonic() - started, 5)

    def test_hanging_endpoint_gets_one_request_and_a_specific_message(self):
        posts = []
        release = threading.Event()

        class Hangs(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(404); self.end_headers()

            def do_POST(self):
                posts.append(self.path)
                release.wait(10)

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hangs)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        config = {"provider": "openai", "model": "slow-local", "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1"}
        with mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}), \
                mock.patch.object(agent_worker, "PROBE_TIMEOUT_SECONDS", 1):
            with self.assertRaisesRegex(RuntimeError, "slow-local did not answer the readiness probe within 1 s"):
                agent_worker.verify_provider(config, SECRET)
        self.assertEqual(["/v1/chat/completions"], posts)

    def test_probe_closes_the_client_it_created(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        closed = []

        class Client:
            async def close(self):
                closed.append(True)

        for outcome in ("calls", "fails"):
            with self.subTest(outcome=outcome):
                closed.clear()

                def answer(_messages, _info, outcome=outcome):
                    if outcome == "fails":
                        raise ConnectionError("reset")
                    return ModelResponse(parts=[ToolCallPart("studio_probe", {"ready": True})])

                model = FunctionModel(answer)
                with mock.patch.dict(os.environ), \
                        mock.patch.object(agent_worker, "_check_model_list"), \
                        mock.patch.object(agent_worker, "_probe_model", return_value=(model, Client())):
                    if outcome == "calls":
                        agent_worker.verify_provider(self.config, SECRET)
                    else:
                        with self.assertRaises(RuntimeError):
                            agent_worker.verify_provider(self.config, SECRET)
                self.assertEqual([True], closed)

    def test_probe_clients_do_not_retry(self):
        cases = {
            "openai": {"provider": "openai", "model": "gpt-4o", "base_url": "https://ai.example/v1"},
            "anthropic": {"provider": "anthropic", "model": "claude-sonnet-4-6", "base_url": ""},
            "ollama": {"provider": "ollama", "model": "llama3.1", "base_url": OLLAMA_DEFAULT_BASE_URL},
        }
        for name, config in cases.items():
            with self.subTest(provider=name), mock.patch.dict(os.environ):
                agent_worker._prepare_environment(config, "" if name == "ollama" else SECRET)
                model, client = agent_worker._probe_model(config, "" if name == "ollama" else SECRET)
                self.assertEqual(config["model"], model.model_name)
                self.assertEqual(0, client.max_retries)
                self.assertIs(client, model.client)
        with mock.patch.dict(os.environ):
            google = {"provider": "google", "model": "gemini-2.5-flash", "base_url": ""}
            agent_worker._prepare_environment(google, SECRET)
            model, client = agent_worker._probe_model(google, SECRET)
            self.assertEqual("gemini-2.5-flash", model.model_name)
            # The probe owns this httpx client, so closing it really closes the connection pool.
            import asyncio
            asyncio.run(agent_worker._close_client(client))
            self.assertTrue(client.is_closed)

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

    def test_model_list_request_does_not_follow_redirects_with_the_key(self):
        received = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.headers.get("Authorization"))
                self.send_response(200); self.end_headers(); self.wfile.write(b'{"data": []}')

            def log_message(self, *_args):
                pass

        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Target)
        location = f"http://127.0.0.1:{target.server_address[1]}/v1/models"

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302); self.send_header("Location", location); self.end_headers()

            def log_message(self, *_args):
                pass

        origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        for server in (target, origin):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{origin.server_address[1]}/v1"
        with mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            with self.assertRaises(agent_worker.ProviderHTTPError) as raised:
                agent_worker._request_json(f"{base_url}/models", SECRET, timeout=5)
            self.assertEqual(302, raised.exception.code)
            agent_worker._check_model_list({**self.config, "base_url": base_url}, SECRET)
        self.assertEqual([], received)

    def test_redaction_catches_provider_key_messages(self):
        message = f"Error code: 401 - Incorrect API key provided: {SECRET}. Get a key at platform.example"
        self.assertNotIn(SECRET, agent_worker._redact(message))
        self.assertNotIn(SECRET, agent_worker._redact(f"rejected token {SECRET[3:]} and sk-ant-{SECRET[3:]}"))
        self.assertNotIn("AIzaSyA1234567890abcdefghijk", agent_worker._redact("bad AIzaSyA1234567890abcdefghijk"))
        server = load_server(ROOT / "demo")
        self.assertNotIn(SECRET, server.safe_agent_error(RuntimeError(message)))
        self.assertEqual("Error code: 401 - Incorrect API key provided: [redacted] Get a key at platform.example",
                         server.safe_agent_error(RuntimeError(message)))

    def test_redaction_leaves_ordinary_errors_readable(self):
        server = load_server(ROOT / "demo")
        for message in (
            "configured API key file is empty",
            "configured API key file is missing or unsafe",
            "API key file permissions must be owner-only (chmod 600)",
            "configured API key file is larger than 4 KB; it must hold only the key",
            "API key file must hold only the key, on one line without spaces",
            "authorization failed",
            "the provider rejected the API key (HTTP 401)",
            "Bearer authentication is required",
        ):
            with self.subTest(message=message):
                self.assertEqual(message, agent_worker._redact(message))
                self.assertEqual(message, server.safe_agent_error(RuntimeError(message)))

    def test_written_drafts_are_announced_as_they_are_written(self):
        emitted = []
        turn = agent_worker.TurnActions(ROOT / "demo", {"mode": "build"})
        with mock.patch.object(agent_worker, "_turn_actions", turn), mock.patch.object(agent_worker, "_emit", emitted.append):
            agent_worker._record_draft(".seeknal/drafts/draft_transform_a.yml")
        self.assertEqual({".seeknal/drafts/draft_transform_a.yml"}, turn.draft_paths)
        self.assertEqual({"type": "draft_written", "data": {"path": ".seeknal/drafts/draft_transform_a.yml"}}, emitted[0]["event"])

    def test_anthropic_client_is_installed_and_builds_offline(self):
        from pydantic_ai.models import infer_model

        self.assertIsNotNone(importlib.util.find_spec("anthropic"))
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "placeholder"}):
            model = infer_model("anthropic:claude-sonnet-4-6")
        self.assertEqual("claude-sonnet-4-6", model.model_name)
        with self.assertRaisesRegex(ValueError, "configured API key file is missing"):
            agent_worker._read_api_key({"provider": "anthropic", "api_key_file": "/nonexistent/anthropic-key"})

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
