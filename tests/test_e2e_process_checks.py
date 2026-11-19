"""The acceptance harnesses' "all owned processes stopped" checks."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parent))

import studio_dmg_e2e as dmg  # noqa: E402
import studio_v1_package_e2e as v1  # noqa: E402


def capped(wait):
    """Keep a failing wait short: the harness itself waits 30 s."""
    return lambda pids, timeout=15: wait(pids, timeout=min(timeout, 3))


class ProcessChecks(unittest.TestCase):
    def test_an_exited_unreaped_child_counts_as_stopped(self):
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        self.addCleanup(child.wait)
        # Exited but not yet reaped by this process: a zombie answers kill(pid, 0).
        self.assertTrue(v1.wait_processes_gone({child.pid}, timeout=10))
        self.assertFalse(v1.process_exists(child.pid))
        self.assertEqual(0, child.wait(timeout=5))

    def test_a_running_process_is_not_stopped(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        self.assertTrue(v1.process_exists(child.pid))
        self.assertFalse(v1.wait_processes_gone({child.pid}, timeout=0.3))

    def test_only_ps_reporting_no_process_or_a_zombie_counts_as_stopped(self):
        calls = []

        def ps(returncode, stdout='', stderr=''):
            def run(argv, **_kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, returncode, stdout, stderr)
            return run

        live = os.getpid()  # kill(pid, 0) succeeds, so ps decides
        with patch.object(v1.subprocess, 'run', side_effect=ps(1)):
            self.assertFalse(v1.process_exists(live))
        with patch.object(v1.subprocess, 'run', side_effect=ps(0, 'Z+\n')):
            self.assertFalse(v1.process_exists(live))
        with patch.object(v1.subprocess, 'run', side_effect=ps(0, 'S+\n')):
            self.assertTrue(v1.process_exists(live))
        for label, run in (
            ('empty output', ps(0, '')),
            ('ps error', ps(2, '', 'ps: sysctl failed')),
            ('no row but a message', ps(1, 'garbage')),
        ):
            with self.subTest(label), patch.object(v1.subprocess, 'run', side_effect=run):
                with self.assertRaisesRegex(RuntimeError, f'cannot check process {live}'):
                    v1.process_exists(live)
        with patch.object(v1.subprocess, 'run', side_effect=OSError('no ps')):
            with self.assertRaisesRegex(RuntimeError, 'cannot check process .* /bin/ps: no ps'):
                v1.process_exists(live)
        self.assertTrue(all(call[0] == '/bin/ps' for call in calls))

    def test_a_ps_on_path_is_never_used(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'ps'
            fake.write_text('#!/bin/sh\nexit 1\n')  # would claim every process is gone
            fake.chmod(0o755)
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
            self.addCleanup(lambda: (child.kill(), child.wait()))
            with patch.dict(os.environ, {'PATH': f'{directory}:/usr/bin:/bin'}):
                self.assertTrue(v1.process_exists(child.pid))
                self.assertIn(child.pid, v1.process_rows())

    def test_dmg_window_close_accepts_a_launcher_the_harness_has_not_reaped_yet(self):
        # The default-demo step starts the launcher itself and reaps it only
        # after close_through_window, as the failing .dmg acceptance did.
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / 'Seeknal Studio.app'
            webframe = app / 'Contents' / 'Resources' / 'studio' / 'bin' / 'webframe'
            window = "import time; time.sleep(30)"
            launcher = subprocess.Popen([
                sys.executable, '-c',
                'import subprocess, sys; '
                f'w = subprocess.Popen([sys.executable, "-c", {window!r}, {str(webframe)!r}, "-w", "page"]); '
                'w.wait(); sys.exit(0)',
            ])
            self.addCleanup(lambda: launcher.poll() is None and (launcher.kill(), launcher.wait()))
            deadline = time.monotonic() + 10
            while not v1.descendants(launcher.pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            with patch.object(dmg.v1, 'wait_processes_gone', side_effect=capped(v1.wait_processes_gone)), \
                    patch.object(dmg.v1, 'api', side_effect=URLError('stopped')):
                result = dmg.close_through_window(launcher.pid, app, 'http://127.0.0.1:1', 'secret')
            self.assertEqual({'owned_at_close': 1, 'all_owned_processes_stopped': True}, result)
            self.assertEqual(0, launcher.wait(timeout=5))


class GatekeeperStepTests(unittest.TestCase):
    def test_quarantine_uses_the_system_xattr_not_one_on_path(self):
        calls = []

        def run(argv, **_kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, '', '')

        def tool(argv, timeout=600):
            calls.append(argv)
            stamp = next(call[4] for call in calls if call[1:3] == ['-w', '-r'])
            return {'argv': argv, 'exit_code': 0, 'stdout': stamp if argv[1] == '-p' else '', 'stderr': ''}

        with patch.object(dmg.subprocess, 'run', side_effect=run), patch.object(dmg, 'tool', side_effect=tool):
            dmg.gatekeeper_assessment(Path('/nonexistent/Seeknal Studio.app'))
        xattr = [call for call in calls if Path(call[0]).name == 'xattr']
        self.assertEqual(2, len(xattr))
        self.assertTrue(all(call[0] == '/usr/bin/xattr' for call in xattr))

if __name__ == '__main__':
    unittest.main()
