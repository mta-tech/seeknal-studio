import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from local_access import LISTEN_FD_ENV, readiness_proof

spec = importlib.util.spec_from_file_location('studio_launch', Path(__file__).resolve().parents[1] / 'launch.py')
launch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launch)


class LauncherTests(unittest.TestCase):
    def test_webframe_environment_is_minimal_and_excludes_governance_and_provider_values(self):
        result = launch.window_environment({
            "HOME": "/tmp/home", "PATH": "/usr/bin", "LANG": "en_US.UTF-8",
            "LC_MESSAGES": "en_US.UTF-8", "DISPLAY": ":1",
            "ATLAS_API_URL": "https://fake-atlas.invalid",
            "OPENAI_API_KEY": "fake-key", "SEEKNAL_STUDIO_CONTROL_NONCE": "private",
            "WF_TOKEN": "webframe-global", "SEEKNAL_GATEWAY_TOKEN": "gateway",
        })
        self.assertEqual({
            "HOME": "/tmp/home", "PATH": "/usr/bin", "LANG": "en_US.UTF-8",
            "LC_MESSAGES": "en_US.UTF-8", "DISPLAY": ":1",
        }, result)

    def test_shutdown_terminates_owned_process(self):
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        try:
            launch.stop(process)
            self.assertIsNotNone(process.poll())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def test_readiness_rejects_exited_backend(self):
        process = subprocess.Popen([sys.executable, '-c', 'raise SystemExit(7)'])
        process.wait()
        with self.assertRaisesRegex(RuntimeError, 'exited \\(7\\)'):
            launch.wait_ready(process, 'http://127.0.0.1:1', SECRET, timeout=.2)


SECRET = 'launcher-secret-0123456789abcdefghijklmnopq'


class Recorder(BaseHTTPRequestHandler):
    """A local service that records raw requests and answers per ``mode``."""

    def do_GET(self):
        raw = self.requestline + '\r\n' + str(self.headers)
        self.server.seen.append(raw)
        mode = self.server.mode
        if mode == 'redirect':
            self.send_response(302)
            self.send_header('Location', self.server.redirect_to)
            self.end_headers()
            return
        challenge = parse_qs(urlparse(self.path).query).get('challenge', [''])[0]
        proof = readiness_proof(SECRET, challenge) if mode == 'honest' else 'f' * 64
        body = json.dumps({'proof': proof}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler signature
        del format, args


class ReadinessProbeTests(unittest.TestCase):
    def serve(self, mode, redirect_to=None):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Recorder)
        server.mode, server.seen, server.redirect_to = mode, [], redirect_to
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f'http://127.0.0.1:{server.server_address[1]}'

    def running(self):
        process = unittest.mock.Mock()
        process.poll.return_value = None
        return process

    def assert_no_secret(self, *servers):
        for server in servers:
            for raw in server.seen:
                self.assertNotIn(SECRET, raw)
                self.assertNotIn('Cookie', raw)
                self.assertNotIn('X-Seeknal-Studio-Token', raw)

    def test_probe_accepts_proof_without_sending_the_secret(self):
        server, url = self.serve('honest')
        launch.wait_ready(self.running(), url, SECRET, timeout=5)
        self.assertTrue(server.seen[0].startswith('GET /api/ready?challenge='))
        self.assert_no_secret(server)

    def test_squatter_without_the_secret_is_rejected_and_learns_nothing(self):
        server, url = self.serve('squatter')
        with self.assertRaisesRegex(RuntimeError, 'could not prove'):
            launch.wait_ready(self.running(), url, SECRET, timeout=5)
        self.assert_no_secret(server)

    def test_probe_follows_no_redirect_and_no_proxy(self):
        elsewhere, elsewhere_url = self.serve('honest')
        redirecting, url = self.serve('redirect', redirect_to=elsewhere_url + '/api/ready')
        with patch.dict(os.environ, {'http_proxy': elsewhere_url, 'HTTP_PROXY': elsewhere_url, 'no_proxy': ''}):
            with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
                launch.wait_ready(self.running(), url, SECRET, timeout=.5)
        self.assertTrue(redirecting.seen)
        self.assertEqual([], elsewhere.seen)
        self.assert_no_secret(redirecting)


class LauncherSecretTests(unittest.TestCase):
    """Drive main() across a workspace switch with every process mocked."""

    def run_launcher(self, *flags, switches=1, last_window_status=0, browser_result=True, browser_error=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        webframe = home / 'webframe'
        webframe.write_text('')
        calls = []
        links = []
        events = []
        listeners = []
        pages = []
        switch_results = [launch.ROOT / 'demo'] * switches

        def popen(command, **kwargs):
            env = kwargs['env']
            calls.append((command, env, kwargs))
            process = unittest.mock.Mock()
            is_server = command[-1].endswith('server.py')
            events.append(('start', 'server' if is_server else 'window', process))
            if not is_server:
                pages.append(Path(command[-1]).read_text())
            if is_server:
                link = Path(env['SEEKNAL_STUDIO_CONTROL_FILE']).parent / 'access-url'
                links.append((link.read_text(), link.stat().st_mode & 0o777))
                # The handed-over descriptor is the launcher's live listening socket.
                descriptor = int(env[LISTEN_FD_ENV])
                with socket.socket(fileno=os.dup(descriptor)) as shared:
                    name = shared.getsockname()
                with socket.create_connection(name, timeout=2):
                    listening = True  # the kernel queues it in the shared backlog
                listeners.append((descriptor, kwargs['pass_fds'], name, listening))
            # The last window closes, which ends the launcher normally.
            is_last_window = command[0] == str(webframe.resolve()) and not switch_results
            process.poll.return_value = last_window_status if is_last_window else None
            return process

        def read_switch(_path, _nonce):
            if switch_results:
                return switch_results.pop()
            if '--browser' in flags:
                raise KeyboardInterrupt
            return None

        runtime = unittest.mock.Mock(python=Path(sys.executable))
        stdout, stderr = io.StringIO(), io.StringIO()
        environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith(('ATLAS_', 'SEEKNAL_STUDIO_'))
        }
        environment.update(HOME=str(home), SEEKNAL_STUDIO_UI_SECRET='inherited-must-not-be-used')
        written = []
        write_page = launch.write_window_page

        def record_page(path, content):
            written.append((path, content))
            write_page(path, content)

        with patch.dict(os.environ, environment, clear=True), \
                patch.object(launch, 'write_window_page', side_effect=record_page), \
                patch.object(sys, 'argv', ['launch.py', '--project', str(launch.ROOT / 'demo'), '--port', '0',
                                           '--webframe', str(webframe), *flags]), \
                patch.object(launch, 'resolve_runtime', return_value=runtime), \
                patch.object(launch.subprocess, 'Popen', side_effect=popen), \
                patch.object(launch, 'wait_ready') as ready, \
                patch.object(launch, 'read_switch', side_effect=read_switch), \
                patch.object(launch, 'stop', side_effect=lambda process: events.append(('stop', None, process))), \
                patch.object(launch.signal, 'signal'), \
                patch.object(launch.time, 'sleep'), \
                patch.object(launch.webbrowser, 'open', return_value=browser_result, side_effect=browser_error) as browser, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = launch.main()
        port = int(next(env for command, env, _ in calls if command[-1].endswith('server.py'))['SEEKNAL_STUDIO_PORT'])
        logs = ''.join(path.read_text() for path in home.rglob('studio-*.log'))
        return {
            'result': result, 'calls': calls, 'links': links, 'ready': ready, 'browser': browser, 'port': port,
            'events': events, 'listeners': listeners, 'output': stdout.getvalue() + stderr.getvalue() + logs,
            'pages': pages, 'written': written,
        }

    def test_same_secret_survives_backend_restart_and_never_reaches_output(self):
        run = self.run_launcher()
        self.assertEqual(0, run['result'])
        port, output = run['port'], run['output']
        servers = [env for command, env, _ in run['calls'] if command[-1].endswith('server.py')]
        windows = [(command, env) for command, env, _ in run['calls'] if not command[-1].endswith('server.py')]
        self.assertEqual((2, 2), (len(servers), len(windows)))
        secrets = {env['SEEKNAL_STUDIO_UI_SECRET'] for env in servers}
        self.assertEqual(1, len(secrets))
        secret = secrets.pop()
        self.assertGreaterEqual(len(secret), 40)
        self.assertNotEqual('inherited-must-not-be-used', secret)
        self.assertEqual([secret, secret], [call.args[2] for call in run['ready'].call_args_list])
        for command, env in windows:
            # The window opens on the private page, never on a URL holding the secret.
            self.assertEqual(['-w', '1584x992'], command[1:3])
            self.assertEqual(launch.WINDOW_PAGE, Path(command[3]).name)
            self.assertTrue(Path(command[3]).parent.name.startswith('seeknal-studio-'))
            self.assertNotIn(secret, ' '.join(command))
            self.assertEqual(secret, env['WF_STUDIO_SESSION'])
            self.assertNotIn('SEEKNAL_STUDIO_UI_SECRET', env)
            self.assertNotIn(LISTEN_FD_ENV, env)
        link = f'http://127.0.0.1:{port}/?studio_session={secret}\n'
        self.assertEqual([(link, 0o600)] * 2, run['links'])
        self.assertIn('Access link file: ', output)
        self.assertIn(f'Seeknal Studio: http://127.0.0.1:{port}\n', output)
        self.assertNotIn(secret, output)

    def test_one_listening_socket_is_handed_to_every_incarnation(self):
        run = self.run_launcher()
        (first, first_fds, first_name, first_listening), (second, second_fds, second_name, second_listening) = run['listeners']
        self.assertEqual(first, second)
        self.assertEqual(((first,), (first,)), (first_fds, second_fds))
        self.assertEqual((('127.0.0.1', run['port']),) * 2, (first_name, second_name))
        self.assertTrue(first_listening and second_listening)
        # Released only when the launcher exits.
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', run['port']))

    def test_previous_incarnation_stops_before_the_next_starts(self):
        events = self.run_launcher()['events']
        first_server = next(process for kind, role, process in events if kind == 'start' and role == 'server')
        starts = [index for index, (kind, role, _) in enumerate(events) if kind == 'start' and role == 'server']
        stopped = next(index for index, (kind, _, process) in enumerate(events) if kind == 'stop' and process is first_server)
        self.assertLess(starts[0], stopped)
        self.assertLess(stopped, starts[1])

    def test_browser_mode_opens_the_one_time_link_once_with_a_note(self):
        run = self.run_launcher('--browser')
        self.assertEqual(0, run['result'])
        calls = run['calls']
        self.assertEqual(2, len(calls))
        secret = calls[0][1]['SEEKNAL_STUDIO_UI_SECRET']
        self.assertEqual(secret, calls[1][1]['SEEKNAL_STUDIO_UI_SECRET'])
        run['browser'].assert_called_once_with(f'http://127.0.0.1:{run["port"]}/?studio_session={secret}')
        self.assertEqual(1, run['output'].count('--browser isolates Studio less on shared machines'))
        self.assertNotIn(secret, run['output'])

    def test_browser_no_open_keeps_managed_service_without_opening_browser(self):
        run = self.run_launcher('--browser', '--no-open')
        self.assertEqual(0, run['result'])
        self.assertEqual(2, len(run['calls']))
        run['browser'].assert_not_called()
        self.assertEqual(1, run['output'].count('Browser auto-open disabled; read the private link from:'))
        self.assertEqual(1, run['output'].count('--browser isolates Studio less on shared machines'))
        secret = run['calls'][0][1]['SEEKNAL_STUDIO_UI_SECRET']
        self.assertNotIn(secret, run['output'])

    def test_browser_open_failure_keeps_service_live_and_names_private_fallback(self):
        for failure in (False, launch.webbrowser.Error('no default browser')):
            with self.subTest(failure=type(failure).__name__):
                options = {'browser_error': failure} if isinstance(failure, Exception) else {'browser_result': failure}
                run = self.run_launcher('--browser', **options)
                self.assertEqual(0, run['result'])
                self.assertEqual(2, len(run['calls']))
                self.assertEqual(1, run['browser'].call_count)
                self.assertEqual(1, run['output'].count('Default browser unavailable; read the private link from:'))
                secret = run['calls'][0][1]['SEEKNAL_STUDIO_UI_SECRET']
                self.assertNotIn(secret, run['output'])

    def test_no_open_requires_browser_mode(self):
        stderr = io.StringIO()
        with patch.object(sys, 'argv', ['launch.py', '--no-open']), \
                patch.object(launch, 'resolve_runtime', return_value=unittest.mock.Mock()), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exited:
            launch.main()
        self.assertEqual(2, exited.exception.code)
        self.assertIn('--no-open requires --browser', stderr.getvalue())

    def test_window_shows_preparing_before_the_service_starts_then_redirects(self):
        run = self.run_launcher()
        kinds = [role for kind, role, _ in run['events'] if kind == 'start']
        # Each incarnation opens its window on the preparing page before the slow service start.
        self.assertEqual(['window', 'server', 'window', 'server'], kinds)
        secret = run['calls'][1][1]['SEEKNAL_STUDIO_UI_SECRET']
        for page in run['pages']:
            self.assertIn('Starting Seeknal Studio…', page)
            self.assertIn(launch.PREPARING_TITLE, page)
            self.assertIn('http-equiv="refresh" content="1"', page)
            self.assertNotIn(secret, page)
        url = f'http://127.0.0.1:{run["port"]}'
        ready = [content for _, content in run['written'] if 'Opening Seeknal Studio' in content]
        self.assertEqual(2, len(ready))
        for content in ready:
            self.assertIn(f'content="0;url={url}/"', content)
            self.assertNotIn(secret, content)
        self.assertIn(f'Preparing Seeknal Studio: {url}\n', run['output'])

    def test_a_window_that_fails_after_the_service_is_ready_fails_the_launch(self):
        for status, message in ((7, 'exited with status 7'), (-11, 'crashed with SIGSEGV')):
            with self.subTest(status=status):
                run = self.run_launcher(last_window_status=status)
                self.assertEqual(1, run['result'])
                self.assertIn(f'The Studio window (Webframe) {message}; Studio quit.', run['output'])
                self.assertIn('Service log: ', run['output'])
        # Closing it (exit 0, or SIGTERM before Webframe handles it) is a normal quit.
        for status in (0, -15):
            with self.subTest(status=status):
                run = self.run_launcher(last_window_status=status)
                self.assertEqual(0, run['result'])
                self.assertNotIn('(Webframe)', run['output'])

    def test_local_startup_limit_is_three_minutes_and_cancellable(self):
        run = self.run_launcher()
        self.assertGreaterEqual(launch.STARTUP_TIMEOUT_SECONDS, 180)
        for call in run['ready'].call_args_list:
            self.assertEqual(launch.STARTUP_TIMEOUT_SECONDS, call.kwargs['timeout'])
            self.assertTrue(callable(call.kwargs['cancelled']))


class WindowPageTests(unittest.TestCase):
    def test_failed_page_escapes_the_message_and_names_the_log(self):
        page = launch.window_page('failed', message='<script>x</script> did not become ready', log='/tmp/a&b.log')
        self.assertIn('Seeknal Studio could not start', page)
        self.assertIn('&lt;script&gt;x&lt;/script&gt; did not become ready', page)
        self.assertIn('/tmp/a&amp;b.log', page)
        self.assertNotIn('http-equiv="refresh"', page)
        self.assertNotIn('<script>', page)

    def test_page_is_replaced_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / launch.WINDOW_PAGE
            launch.write_window_page(path, 'one')
            launch.write_window_page(path, 'two')
            self.assertEqual('two', path.read_text())
            self.assertEqual([launch.WINDOW_PAGE], os.listdir(directory))


class PreparingLifecycleTests(unittest.TestCase):
    """main() with real child processes: a slow service and a window that closes."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        # Stands in for the runtime's python: records its pid and "imports" for a minute.
        self.service = self.home / 'slow-service'
        self.service.write_text('#!/bin/sh\necho $$ > "$HOME/service.pid"\nexec /bin/sleep 60\n')
        self.service.chmod(0o755)
        self.webframe = self.home / 'webframe'

    def make_window(self, body):
        self.webframe.write_text('#!/bin/sh\necho $$ > "$HOME/window.pid"\n' + body)
        self.webframe.chmod(0o755)

    def pid(self, name):
        path = self.home / name
        return int(path.read_text()) if path.is_file() else None

    def run_main(self):
        runtime = unittest.mock.Mock(python=self.service)
        environment = {key: value for key, value in os.environ.items() if not key.startswith(('ATLAS_', 'SEEKNAL_STUDIO_'))}
        environment.update(HOME=str(self.home))
        stdout, stderr = io.StringIO(), io.StringIO()
        started = time.monotonic()
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(sys, 'argv', ['launch.py', '--project', str(launch.ROOT / 'demo'), '--port', '0',
                                           '--webframe', str(self.webframe)]), \
                patch.object(launch, 'resolve_runtime', return_value=runtime), \
                patch.object(launch.signal, 'signal'), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = launch.main()
        return result, time.monotonic() - started, stdout.getvalue() + stderr.getvalue()

    def assert_gone(self, pid):
        self.assertIsNotNone(pid)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_closing_the_window_while_preparing_stops_the_service(self):
        # The user closes the window after 1.5 s; the service is still starting.
        self.make_window('cat "$3" > "$HOME/page.html"\nexec /bin/sleep 1.5\n')
        result, seconds, output = self.run_main()
        self.assertEqual(0, result)
        self.assertLess(seconds, 15)
        self.assertNotIn('Access link file:', output)
        self.assertIn('Starting Seeknal Studio', (self.home / 'page.html').read_text())
        self.assert_gone(self.pid('window.pid'))
        self.assert_gone(self.pid('service.pid'))

    def test_a_window_that_crashes_while_preparing_fails_the_launch_and_stops_the_service(self):
        for body, message in (
            ('sleep 2.5\nkill -SEGV $$\n', 'crashed with SIGSEGV'),
            ('exit 3\n', 'exited with status 3'),
        ):
            with self.subTest(message=message):
                for name in ('window.pid', 'service.pid'):
                    (self.home / name).unlink(missing_ok=True)
                self.make_window(body)
                result, seconds, output = self.run_main()
                self.assertEqual(1, result)
                self.assertLess(seconds, 15)
                self.assertIn(f'The Studio window (Webframe) {message}; Studio quit.', output)
                self.assertNotIn('Access link file:', output)
                self.assert_gone(self.pid('window.pid'))
                if self.pid('service.pid') is not None:
                    self.assert_gone(self.pid('service.pid'))

    def test_a_window_closed_at_once_is_noted_but_is_a_normal_quit(self):
        self.make_window('exec /bin/sleep 0.3\n')
        result, _, output = self.run_main()
        self.assertEqual(0, result)
        self.assertRegex(output, r'The Studio window closed [01]\.\d s after it opened; Studio quit\.')

    def test_start_up_limit_shows_an_error_in_the_window_not_a_hang(self):
        # The window stays open past the limit, reads its page, then the user closes it.
        self.make_window(
            'sleep 4\ncat "$3" > "$HOME/page.html"\n'
            'if kill -0 "$(cat "$HOME/service.pid")" 2>/dev/null; then echo alive; else echo gone; fi > "$HOME/service-state"\n'
        )
        with patch.object(launch, 'STARTUP_TIMEOUT_SECONDS', 1):
            result, seconds, output = self.run_main()
        self.assertEqual(1, result)
        self.assertLess(seconds, 20)
        page = (self.home / 'page.html').read_text()
        self.assertIn('Seeknal Studio could not start', page)
        self.assertIn('did not become ready within 1 seconds', page)
        self.assertIn('studio-', page)  # names the service log
        # Only the window remained while it showed the error.
        self.assertEqual('gone', (self.home / 'service-state').read_text().strip())
        self.assertIn('did not become ready within 1 seconds', output)
        self.assert_gone(self.pid('service.pid'))


class RemoteStartTests(unittest.TestCase):
    def test_closing_the_window_while_ssh_connects_stops_the_session_and_starts_no_gateway(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        webframe = home / 'webframe'
        webframe.write_text('')
        commands, windows = [], []
        session = unittest.mock.Mock()

        def popen(command, **_kwargs):
            commands.append(command)
            process = unittest.mock.Mock()
            process.poll.return_value = None
            if command[0] == str(webframe.resolve()):
                windows.append(process)
            return process

        def connect():
            # The user closes the window while SSH is still connecting.
            windows[-1].poll.return_value = 0

        session.start.side_effect = connect
        session.gateway_environment.return_value = {}
        switches = [launch.RemoteTarget('example.invalid', '/srv/project')]
        environment = {key: value for key, value in os.environ.items() if not key.startswith(('ATLAS_', 'SEEKNAL_STUDIO_'))}
        environment.update(HOME=str(home))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(sys, 'argv', ['launch.py', '--project', str(launch.ROOT / 'demo'), '--port', '0',
                                           '--webframe', str(webframe)]), \
                patch.object(launch, 'resolve_runtime', return_value=unittest.mock.Mock(python=Path(sys.executable))), \
                patch.object(launch.subprocess, 'Popen', side_effect=popen), \
                patch.object(launch, 'RemoteSession', return_value=session), \
                patch.object(launch, 'wait_ready'), \
                patch.object(launch, 'read_switch', side_effect=lambda *_: switches.pop() if switches else None), \
                patch.object(launch, 'stop'), \
                patch.object(launch.signal, 'signal'), \
                patch.object(launch.time, 'sleep'), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = launch.main()
        self.assertEqual(0, result)
        session.start.assert_called_once_with()
        session.stop.assert_called_once_with()
        self.assertFalse([command for command in commands if command[-1].endswith('remote_gateway.py')])
        # The local service and the two windows (local, then remote) only.
        self.assertEqual(['window', 'server', 'window'],
                         ['server' if command[-1].endswith('server.py') else 'window' for command in commands])


class LostConnectionTests(unittest.TestCase):
    """The window holds text that is not saved, so it has to outlive the connection."""

    def launch(self, starts, *, quit_when, broken_gateways=()):
        """Run main(): the user opens a remote project, whose connection is lost at once.

        ``starts`` is what each SSH start does (None or an error); the user closes
        the window once ``quit_when(started)`` holds. A pause takes its full time.
        """
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        webframe = home / 'webframe'
        webframe.write_text('')
        started, stopped, notices, windows = [], [], [], []
        now = [1000.0]

        def popen(command, **kwargs):
            process = unittest.mock.Mock()
            process.poll.return_value = None
            process.kind = 'window' if command[0] == str(webframe.resolve()) else Path(command[-1]).name
            started.append(process.kind)
            (windows if process.kind == 'window' else notices).append(
                process if process.kind == 'window' else kwargs['env'].get('SEEKNAL_STUDIO_NOTICE'))
            maybe_quit()
            return process

        def maybe_quit():
            if quit_when(started):
                windows[-1].poll.return_value = 0

        def start():
            started.append('ssh')
            maybe_quit()
            error = starts.pop(0) if starts else None
            if error:
                raise error

        def sleep(seconds):
            now[0] += seconds

        def ready(*_args, **_options):
            if started.count('remote_gateway.py') in broken_gateways and started[-1] == 'remote_gateway.py':
                raise RuntimeError('the service did not become ready')

        target = launch.RemoteTarget('example.invalid', '/srv/project')
        session = unittest.mock.Mock(target=target)
        session.start.side_effect = start
        session.alive.return_value = False
        session.gateway_environment.return_value = {}
        switches = [target]
        environment = {key: value for key, value in os.environ.items() if not key.startswith(('ATLAS_', 'SEEKNAL_STUDIO_'))}
        environment.update(HOME=str(home))
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(sys, 'argv', ['launch.py', '--project', str(launch.ROOT / 'demo'), '--port', '0',
                                           '--webframe', str(webframe)]), \
                patch.object(launch, 'resolve_runtime', return_value=unittest.mock.Mock(python=Path(sys.executable))), \
                patch.object(launch.subprocess, 'Popen', side_effect=popen), \
                patch.object(launch, 'RemoteSession', return_value=session), \
                patch.object(launch, 'clock', side_effect=lambda: now[0]), \
                patch.object(launch, 'awake', side_effect=lambda: now[0]), \
                patch.object(launch, 'wait_ready', side_effect=ready), \
                patch.object(launch, 'read_switch', side_effect=lambda *_: switches.pop() if switches else None), \
                patch.object(launch, 'stop', side_effect=lambda process: process and stopped.append(process.kind)), \
                patch.object(launch.signal, 'signal'), \
                patch.object(launch.time, 'sleep', side_effect=sleep), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(0, launch.main())
        return started, stopped, notices, now[0] - 1000.0

    OPENED = ['window', 'server.py', 'window', 'ssh', 'remote_gateway.py']  # The switch itself opens a new window.

    def test_a_lost_connection_keeps_the_window(self):
        started, stopped, notices, _ = self.launch([], quit_when=lambda started: started.count('server.py') == 2)
        # One reconnect, and the local project when the connection is lost again.
        self.assertEqual([*self.OPENED, 'ssh', 'remote_gateway.py', 'server.py'], started)
        self.assertEqual('window', stopped[0])
        self.assertNotIn('window', stopped[1:-2])
        self.assertIn('example.invalid', notices[-1])

    def test_it_keeps_trying_for_a_minute_until_the_network_is_back(self):
        offline = OSError('network is unreachable')
        started, _, notices, _ = self.launch([None, offline, offline, offline],
                                             quit_when=lambda started: started.count('remote_gateway.py') == 2)
        expected = [*self.OPENED, 'ssh', 'ssh', 'ssh', 'ssh', 'remote_gateway.py']
        self.assertEqual(expected, started[:len(expected)])
        self.assertEqual([None, None, None], notices[:3])

    def test_a_service_that_does_not_start_in_that_minute_is_tried_again_too(self):
        started, _, notices, _ = self.launch([], broken_gateways={2}, quit_when=lambda started: started.count('remote_gateway.py') == 3)
        expected = [*self.OPENED, *['ssh', 'remote_gateway.py'] * 2]
        self.assertEqual(expected, started[:len(expected)])
        self.assertEqual([None] * 4, notices[:4])

    def test_it_opens_the_local_project_when_the_minute_is_over(self):
        started, _, notices, seconds = self.launch([None] + [OSError('network is unreachable')] * 100,
                                                   quit_when=lambda started: started.count('server.py') == 2)
        self.assertEqual([*self.OPENED, 'server.py'], [kind for index, kind in enumerate(started) if kind != 'ssh' or index == 3])
        self.assertTrue(launch.RECONNECT_TRY_SECONDS <= seconds <= launch.RECONNECT_TRY_SECONDS + 10, seconds)
        self.assertIn('network is unreachable', notices[-1])

    def test_closing_the_window_ends_the_tries(self):
        started, _, _, _ = self.launch([None] + [OSError('network is unreachable')] * 100,
                                       quit_when=lambda started: started.count('ssh') == 3)
        self.assertEqual([*self.OPENED, 'ssh', 'ssh'], started)

    def test_a_project_that_cannot_be_opened_is_not_tried_for_a_minute(self):
        started, _, notices, _ = self.launch([RuntimeError('wrong password')], quit_when=lambda started: started.count('server.py') == 2)
        self.assertEqual(['window', 'server.py', 'window', 'ssh', 'server.py'], started)
        self.assertIn('wrong password', notices[-1])


class CancellableReadinessTests(unittest.TestCase):
    def test_a_blocked_probe_does_not_delay_noticing_a_closed_window(self):
        # A listener that never accepts: each probe would block for its full timeout.
        with socket.create_server(('127.0.0.1', 0)) as silent:
            url = f'http://127.0.0.1:{silent.getsockname()[1]}'
            process = unittest.mock.Mock()
            process.poll.return_value = None
            closed_at = time.monotonic() + 0.5
            started = time.monotonic()
            with self.assertRaises(launch.StartupCancelled):
                launch.wait_ready(process, url, SECRET, timeout=30, cancelled=lambda: time.monotonic() > closed_at)
            self.assertLess(time.monotonic() - started, 2)


class DefaultProjectTests(unittest.TestCase):
    """Without --project, an app launch opens a per-user copy of its demo."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.studio = self.root / 'Seeknal Studio.app' / 'Contents' / 'Resources' / 'studio'
        (self.studio / 'demo').mkdir(parents=True)
        (self.studio / 'demo' / 'seeknal_project.yml').write_text('name: demo\n')
        self.config = self.root / 'private' / 'projects.json'
        environment = {key: value for key, value in os.environ.items() if not key.startswith('SEEKNAL_STUDIO_')}
        environment.update(HOME=str(self.home), SEEKNAL_STUDIO_PROJECTS_FILE=str(self.config))
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        support = 'Library/Application Support/Seeknal Studio' if sys.platform == 'darwin' else '.config/seeknal-studio'
        self.user_demo = self.home / support / 'Demo'

    def remember(self, path):
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({'last': str(path), 'recent': [str(path)]}))
        self.config.chmod(0o600)

    def launch_selection(self, *flags):
        """Run main() up to the first service start and return its project."""
        class Started(Exception):
            pass

        def popen(command, **kwargs):
            raise Started(kwargs['env']['SEEKNAL_STUDIO_PROJECT'])

        runtime = unittest.mock.Mock(python=Path(sys.executable))
        with patch.object(sys, 'argv', ['launch.py', '--browser', *flags]), \
                patch.object(launch, 'resolve_runtime', return_value=runtime), \
                patch.object(launch.subprocess, 'Popen', side_effect=popen), \
                patch.object(launch.signal, 'signal'), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(Started) as started:
                launch.main()
        return Path(started.exception.args[0])

    def test_dev_checkout_default_is_the_checkout_demo_and_copies_nothing(self):
        self.assertEqual(launch.ROOT / 'demo', launch.default_project())
        self.assertEqual(launch.ROOT / 'demo', self.launch_selection())
        self.assertFalse(self.user_demo.exists())

    def test_app_default_is_the_user_copy_on_every_launch(self):
        with patch.object(launch, 'ROOT', self.studio):
            first = self.launch_selection()
            (first / 'edited').write_text('kept\n')
            second = self.launch_selection()
        self.assertEqual((self.user_demo, self.user_demo), (first, second))
        self.assertEqual('kept\n', (second / 'edited').read_text())
        self.assertEqual(['seeknal_project.yml'], sorted(p.name for p in (self.studio / 'demo').iterdir()))

    def test_remembered_bundle_demo_is_ignored_for_the_user_copy(self):
        self.remember(self.studio / 'demo')
        self.assertIsNone(launch.remembered_project())
        with patch.object(launch, 'ROOT', self.studio):
            self.assertEqual(self.user_demo, self.launch_selection())

    def test_explicit_project_inside_an_app_bundle_is_refused(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exited:
            self.launch_selection('--project', str(self.studio / 'demo'))
        self.assertEqual(2, exited.exception.code)
        self.assertIn('copy it out of the bundle', stderr.getvalue())
        self.assertFalse(self.user_demo.exists())


if __name__ == '__main__':
    unittest.main()
