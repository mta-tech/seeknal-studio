"""Agent-mode behaviour of the owned worker: tool failures, edits and failed turns."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from runtime_resolver import resolve_runtime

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
from engine_bridge import GRAPH_TIMEOUT_SECONDS  # noqa: E402


class GraphToolFailureTests(unittest.TestCase):
    def turn(self) -> agent_worker.TurnActions:
        turn = agent_worker.TurnActions((ROOT / "demo").resolve(), {"mode": "ask"})
        patcher = mock.patch.object(agent_worker, "_turn_actions", turn)
        patcher.start()
        self.addCleanup(patcher.stop)
        return turn

    def test_worker_waits_as_long_as_the_server_for_the_graph(self):
        server = (ROOT / "server.py").read_text()
        self.assertIn("from engine_bridge import GRAPH_TIMEOUT_SECONDS", server)
        self.assertIn('timeout=GRAPH_TIMEOUT_SECONDS if action == "graph"', server)
        turn = self.turn()
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps({"nodes": [], "advisory": {"complete": True}}))
        with mock.patch.object(agent_worker.subprocess, "run", return_value=completed) as run:
            turn.pipeline_graph()
        self.assertEqual(GRAPH_TIMEOUT_SECONDS, run.call_args.kwargs["timeout"])

    def test_timeout_returns_a_tool_message_and_is_not_retried_in_the_turn(self):
        turn = self.turn()
        timeout = subprocess.TimeoutExpired(["graph"], GRAPH_TIMEOUT_SECONDS)
        with mock.patch.object(agent_worker.subprocess, "run", side_effect=timeout) as run:
            found = agent_worker.find_pipeline_nodes("customer_id")
            focused = agent_worker.focus_pipeline_node("transform.customer_ltv")
        self.assertIn("timed out", found)
        self.assertIn("search_project_files", found)
        self.assertIn("timed out", focused)
        self.assertEqual(1, run.call_count)
        self.assertEqual([], turn.node_ids)

    def test_bridge_failure_and_invalid_output_return_tool_messages(self):
        failures = (
            subprocess.CompletedProcess([], 1, stdout="", stderr="Traceback: secret detail"),
            subprocess.CompletedProcess([], 0, stdout="not json"),
            subprocess.CompletedProcess([], 0, stdout=json.dumps(["not", "a", "snapshot"])),
            OSError("exec failed"),
        )
        for failure in failures:
            with self.subTest(failure=repr(failure)[:60]):
                self.turn()
                options = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with mock.patch.object(agent_worker.subprocess, "run", **options):
                    found = agent_worker.find_pipeline_nodes("orders")
                    focused = agent_worker.focus_pipeline_node("source.orders")
                self.assertIn("Could not read the saved pipeline graph", found)
                self.assertIn("Could not read the saved pipeline graph", focused)
                self.assertNotIn("secret detail", found + focused)


class FailedTurnDraftTests(unittest.TestCase):
    def test_failed_turn_still_reports_drafts_it_wrote(self):
        draft = ".seeknal/drafts/draft_transform_partial.yml"

        async def failing_turn(project, _config, _key, _question, _history, _request_id, context=None):
            agent_worker._turn_actions = agent_worker.TurnActions(project, context)
            agent_worker._turn_actions.draft_paths.add(draft)
            raise RuntimeError("The next request would exceed the tool_calls_limit of 48")

        lines = [
            json.dumps({"project_path": str(ROOT / "demo"), "nonce": "n", "token": "t",
                        "config": {**EXAMPLE_CONFIG, "api_key_file": "/unused"}}),
            json.dumps({"operation": "ask", "request_id": "r1", "session_id": "s1",
                        "question": "build it", "context": {"mode": "build"}}),
        ]
        emitted: list[dict] = []
        # main() marks Studio's input closed at EOF; later ask_user tests need it open.
        self.addCleanup(agent_worker._INPUT_CLOSED.clear)
        self.addCleanup(setattr, agent_worker, "_ACTIVE_SESSION", agent_worker._ACTIVE_SESSION)
        with mock.patch.object(sys, "stdin", io.StringIO("\n".join(lines) + "\n")), \
                mock.patch.object(agent_worker, "_emit", emitted.append), \
                mock.patch.object(agent_worker, "_sdk_identity", return_value={}), \
                mock.patch.object(agent_worker, "_read_api_key", return_value="synthetic"), \
                mock.patch.object(agent_worker, "verify_provider"), \
                mock.patch.object(agent_worker, "verify_effective_tools", return_value=[]), \
                mock.patch.object(agent_worker, "_run_turn", failing_turn):
            self.assertEqual(0, agent_worker.main())
        response = next(message for message in emitted if message.get("type") == "response")
        self.assertFalse(response["ok"])
        self.assertIn("tool_calls_limit", response["error"])
        self.assertEqual([draft], response["draft_paths"])
        self.assertIsNone(agent_worker._turn_actions)

    def test_build_turn_limits_allow_multi_node_pipelines(self):
        self.assertGreaterEqual(agent_worker.TURN_LIMITS["build"]["tool_calls_limit"], 40)
        self.assertEqual(16, agent_worker.TURN_LIMITS["ask"]["tool_calls_limit"])


class ModelTurnTests(unittest.TestCase):
    """Drive _run_turn with a scripted pydantic-ai FunctionModel: no network."""

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.project = Path(cls.temporary.name) / "project"
        shutil.copytree(ROOT / "demo", cls.project)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def run_turn(self, script, context, question="Change the filter"):
        """Run one turn; ``script(messages, info)`` yields stream chunks per request."""
        from pydantic_ai.models.function import FunctionModel
        from seeknal.ask.agents import agent as seeknal_agent

        seen: list = []

        async def stream(messages, info):
            seen.append((messages, info))
            for chunk in script(len(seen), messages, info):
                yield chunk

        config = {**EXAMPLE_CONFIG, "sdk_root": str(RUNTIME.sdk_root)}
        real_create_agent = seeknal_agent.create_agent
        model = FunctionModel(stream_function=stream)

        def create_agent(*args, **kwargs):
            created = real_create_agent(*args, **kwargs)
            agent = created[0]
            run_stream_events = agent.run_stream_events
            # Every model request of the turn goes to the scripted model.
            agent.run_stream_events = lambda *a, **kw: run_stream_events(*a, model=model, **kw)
            return created

        with mock.patch.dict(os.environ), \
                mock.patch.object(seeknal_agent, "create_agent", create_agent), \
                mock.patch.object(agent_worker, "_emit"):
            try:
                output = asyncio.run(agent_worker._run_turn(
                    self.project, config, "test-only-key", question, [], "request", context,
                ))
            finally:
                agent_worker._turn_actions = None
        return output, seen

    @staticmethod
    def propose(content):
        from pydantic_ai.models.function import DeltaToolCall

        def script(request, _messages, _info):
            if request == 1:
                yield {0: DeltaToolCall(name="propose_editor_edit", json_args=json.dumps({"content": content}))}
            else:
                yield "Suggested a change."
        return script

    def edit_context(self, content="kind: transform\nname: customer_ltv\n# unsaved marker\n"):
        return {
            "mode": "edit", "node_id": "transform.customer_ltv",
            "editor": {"path": "seeknal/transforms/customer_ltv.yml", "content": content},
        }

    def test_edit_mode_returns_a_proposal_and_sends_the_buffer_once(self):
        context = self.edit_context()
        proposed = context["editor"]["content"] + "# reviewed\n"
        output, seen = self.run_turn(self.propose(proposed), context)
        self.assertEqual({"path": context["editor"]["path"], "content": proposed}, output["editor_proposal"])
        self.assertEqual({"propose_editor_edit", "read_pipeline", "search_pipelines", "search_project_files",
                          "find_pipeline_nodes", "focus_pipeline_node", "ask_user"},
                         {tool.name for tool in seen[0][1].function_tools})
        request = seen[0][0][-1]
        instructions = request.instructions or ""
        user_prompt = json.dumps([part.content for part in request.parts if part.part_kind == "user-prompt"])
        self.assertNotIn("# unsaved marker", instructions)
        self.assertIn('"node_id": "transform.customer_ltv"', instructions)
        self.assertIn("# unsaved marker", user_prompt)

    def test_ask_and_edit_instructions_require_a_text_answer(self):
        def answer(_request, _messages, _info):
            yield "transform.customer_ltv outputs customer_id."

        rule = "Always end the turn with a text answer to the user's question"
        for context in ({"mode": "ask", "node_id": "transform.customer_ltv"}, self.edit_context()):
            with self.subTest(mode=context["mode"]):
                _output, seen = self.run_turn(answer, context, question="Which node outputs customer_id?")
                instructions = seen[0][0][-1].instructions or ""
                self.assertIn(rule, instructions)
                self.assertIn("Focusing a node", instructions)

    def test_edit_mode_rejects_a_proposal_identical_to_the_buffer(self):
        context = self.edit_context()
        output, seen = self.run_turn(self.propose(context["editor"]["content"]), context)
        self.assertNotIn("editor_proposal", output)
        tool_returns = [part for message in seen[1][0] for part in getattr(message, "parts", [])
                        if part.part_kind == "tool-return"]
        self.assertIn("identical", str(tool_returns[-1].content))

    def test_request_without_context_is_read_only(self):
        from pydantic_ai.models.function import DeltaToolCall

        def script(request, _messages, _info):
            yield {0: DeltaToolCall(name="write_draft", json_args=json.dumps(
                {"file_name": "draft_transform_x.yml", "content": "kind: transform\n"}))}

        # The mode's own toolset, not the global allowlist, guards the stream.
        with self.assertRaisesRegex(RuntimeError, "unavailable tool write_draft"):
            self.run_turn(script, None, question="Write a draft")
        self.assertFalse((self.project / ".seeknal" / "drafts" / "draft_transform_x.yml").exists())


if __name__ == "__main__":
    unittest.main()
