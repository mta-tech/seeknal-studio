"""Checks the live acceptance scripts make before they start waiting or connecting."""

import io
import json
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_readiness  # noqa: E402
import pilot_e2e  # noqa: E402
import pilot_native  # noqa: E402
import studio_v1_ssh_e2e as ssh_e2e  # noqa: E402
from agent_readiness import agent_ready  # noqa: E402

NOT_CONFIGURED = {"state": "not_configured", "ready": False, "configured": False}


class AgentReadinessTests(unittest.TestCase):
    def test_only_a_ready_agent_is_ready(self):
        self.assertTrue(agent_ready({"state": "ready", "ready": True}))
        for status in ({}, {"state": "configuring", "ready": False}, {"state": "failed", "ready": False}):
            with self.subTest(status=status):
                self.assertFalse(agent_ready(status))

    def test_the_pilots_stop_at_once_without_a_provider(self):
        def respond(*_args, **_kwargs):
            return io.BytesIO(json.dumps(NOT_CONFIGURED).encode())

        for script, wait in (
            (pilot_e2e, lambda: pilot_e2e.wait_api("/api/agent/status", pilot_e2e.agent_ready, 5, "agent")),
            (pilot_native, lambda: pilot_native.wait_ready(timeout=5)),
        ):
            with self.subTest(script=script.__name__), mock.patch.object(script, "urlopen", respond):
                started = time.monotonic()
                with self.assertRaisesRegex(AssertionError, "no AI provider configured"):
                    wait()
                self.assertLess(time.monotonic() - started, 2)

    def test_the_real_pilot_keeps_the_workspace_without_a_provider(self):
        unconfigured = dict(agent_readiness.agent_runtime.UNCONFIGURED)
        with mock.patch.object(agent_readiness.agent_runtime, "load_saved_config", return_value=(unconfigured, None)), \
                mock.patch.object(pilot_e2e, "prepare_workspace") as prepare:
            with self.assertRaisesRegex(AssertionError, "no AI provider configured"):
                pilot_e2e.main()
        prepare.assert_not_called()


class SshHostTests(unittest.TestCase):
    def test_a_login_or_an_ssh_config_alias_is_accepted(self):
        for host in ("builder@host.example.test", "studio-host", "host.example.test"):
            with self.subTest(host=host):
                ssh_e2e.require_safe_host(host)

    def test_anything_else_is_refused(self):
        for host in ("", "-oProxyCommand=id", "host;id", "host name", "user@", "$(id)"):
            with self.subTest(host=host), self.assertRaises(AssertionError):
                ssh_e2e.require_safe_host(host)


if __name__ == "__main__":
    unittest.main()
