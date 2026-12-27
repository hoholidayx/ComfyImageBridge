"""Windows ComfyUI startup contracts. Native tests use a disposable CPU-only HTTP listener."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from textwrap import dedent
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from comfy_workflow_api import WorkflowAPI
from comfy_workflow_api.backend import BackendUnavailable
from comfy_workflow_api.client import Client
from comfy_workflow_api.platforms import windows_comfyui as win
from comfy_workflow_api.platforms.windows import WindowsGenerationRuntime
from comfy_workflow_api.platforms.windows_process import Process, listener_identity, process_info
from comfy_workflow_api.shared.queues import image_queue
from comfy_workflow_api.storage import read_json, write_json


def backend(root, port=8188):
    url = f'http://127.0.0.1:{port}'
    service = {'comfy_dir': str(root / 'portable' / 'ComfyUI'), 'startup_timeout_seconds': 2,
               'windows_args': ['-u', '-s', 'ComfyUI/main.py', '--port', str(port), '--vram-headroom', '1']}
    settings = {'base_url': url, 'wait_timeout': 30, 'service': service, 'environment_monitor': {'auto_start': True}}
    return SimpleNamespace(client=Client(url), data=root / 'data', settings=settings)


class EnsureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.backend = backend(self.root)
        self.runtime = WindowsGenerationRuntime(self.backend)
        self.comfy = self.runtime.comfy
        self.comfy.python.parent.mkdir(parents=True)
        self.comfy.python.touch()
        self.comfy.comfy.mkdir()
        (self.comfy.comfy / 'main.py').touch()
        self.owner = Process(42, 1234, self.comfy.python)
        self.listener = self.enterContext(patch.object(win, 'listener_process', return_value=None))
        self.info = self.enterContext(patch.object(win, 'process_info', return_value=self.owner))
        self.inventory = self.enterContext(patch.object(win, 'portable_server_running', return_value=False))
        self.free = self.enterContext(patch.object(win, 'check_port_free'))
        self.lock = self.enterContext(patch.object(win, 'startup_mutex', return_value=nullcontext()))
        self.enterContext(patch.object(subprocess, 'DETACHED_PROCESS', 8, create=True))
        self.enterContext(patch.object(subprocess, 'CREATE_NEW_PROCESS_GROUP', 512, create=True))
        self.child = Mock(pid=self.owner.pid)
        self.child.poll.return_value = None
        self.spawn = self.enterContext(patch.object(subprocess, 'Popen', side_effect=self.launch))
        self.http = self.enterContext(patch.object(self.backend.client, 'request', side_effect=self.api_reply))

    @staticmethod
    def api_reply(path, **kwargs):
        if path == '/system_stats':
            return {'system': {'comfyui_version': '0.48.0'}}
        if path == '/prompt':
            return {'exec_info': {'queue_remaining': 0}}
        raise AssertionError(path)

    def launch(self, command, **kwargs):
        self.listener.return_value = self.owner
        kwargs['stdout'].write(b'synthetic launcher stdout\n')
        return self.child

    def test_healthy_immediate_reuse_without_launch_configuration_or_state(self):
        self.listener.return_value = self.owner
        self.comfy.service.pop('windows_args')
        self.runtime.require_ready(None)
        self.assertEqual([c.args[0] for c in self.http.call_args_list], ['/system_stats', '/prompt'])
        self.assertFalse(self.comfy.home.exists())
        self.lock.assert_not_called()
        self.inventory.assert_not_called()
        self.spawn.assert_not_called()

    def test_disabled_and_wrong_endpoint(self):
        self.comfy.auto = False
        with self.assertRaisesRegex(BackendUnavailable, 'disabled'):
            self.runtime.require_ready(lambda: True)
        self.listener.return_value = self.owner
        self.http.side_effect = lambda path, **kw: {'system': {}} if path == '/system_stats' else {}
        with self.assertRaisesRegex(BackendUnavailable, 'no ready ComfyUI API'):
            self.runtime.require_ready(None)
        self.http.side_effect = lambda path, **kw: self.api_reply(path) if path == '/system_stats' else {}
        with self.assertRaisesRegex(BackendUnavailable, 'no ready ComfyUI API'):
            self.runtime.require_ready(None)
        self.backend.client.base_url = 'http://localhost:8189'
        with self.assertRaisesRegex(ValueError, 'configured base_url'):
            WindowsGenerationRuntime(self.backend)
        self.spawn.assert_not_called()

    def test_unrelated_listener_or_denied_inspection_cannot_start(self):
        self.listener.return_value = Process(8, 99, self.root / 'other' / 'python.exe')
        with self.assertRaisesRegex(BackendUnavailable, 'outside the configured'):
            self.comfy.ensure()
        self.listener.side_effect = PermissionError('listener access denied')
        with self.assertRaisesRegex(BackendUnavailable, 'access denied'):
            self.comfy.ensure()
        self.http.assert_not_called()
        self.spawn.assert_not_called()

    def test_config_inventory_and_reserved_port_fail_closed(self):
        args = self.comfy.service['windows_args']
        args[4] = '8199'
        with self.assertRaisesRegex(BackendUnavailable, 'match base_url'):
            self.comfy.ensure()
        args[4] = '8188'
        self.inventory.side_effect = PermissionError('CIM access denied')
        with self.assertRaisesRegex(BackendUnavailable, 'CIM access denied'):
            self.comfy.ensure()
        self.inventory.side_effect = None
        self.free.side_effect = PermissionError('reserved port')
        with self.assertRaisesRegex(BackendUnavailable, 'reserved port'):
            self.comfy.ensure()
        self.spawn.assert_not_called()

    def test_cold_native_command_preserves_arguments_handles_and_instance(self):
        with patch.dict(os.environ, {'PYTHONPATH': 'bridge-only', 'VIRTUAL_ENV': 'bridge-only'}):
            self.assertEqual(self.comfy.ensure(), self.owner.identity)
        call = self.spawn.call_args
        self.assertEqual(call.args[0], [str(self.comfy.python), *self.comfy.service['windows_args']])
        self.assertEqual(call.kwargs['cwd'], self.comfy.comfy.parent)
        self.assertEqual(call.kwargs['creationflags'], 8 | 512)
        self.assertEqual(call.kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(call.kwargs['stderr'], subprocess.STDOUT)
        self.assertTrue(call.kwargs['close_fds'])
        self.assertNotIn('PYTHONPATH', call.kwargs['env'])
        self.assertNotIn('VIRTUAL_ENV', call.kwargs['env'])
        state = read_json(self.comfy.state)
        self.assertEqual((state['phase'], state['pid'], state['launcher_instance'], state['listener_instance']),
                         ('ready', self.owner.pid, self.owner.identity, self.owner.identity))
        self.assertIn('synthetic launcher stdout', Path(state['log']).read_text())
        self.assertEqual(self.comfy.ensure(), self.owner.identity)
        self.spawn.assert_called_once()

    def test_existing_script_keeps_working_directory_and_can_hand_off(self):
        self.comfy.service.pop('windows_args')
        self.enterContext(patch.dict(os.environ, {'SystemRoot': str(self.root)}))
        entry = self.root / 'Host Launcher' / 'original.cmd'
        entry.parent.mkdir()
        entry.touch()
        self.comfy.service['run_script'] = str(entry)
        self.info.return_value = Process(7, 123, self.root / 'cmd.exe')
        self.child.pid = 7
        self.child.poll.return_value = 0
        self.listener.side_effect = [None, None, None, self.owner, self.owner]
        self.assertEqual(self.comfy.ensure(), self.owner.identity)
        self.assertTrue(self.spawn.call_args.args[0].endswith(f'/c ""{entry}""'))
        self.assertEqual(self.spawn.call_args.kwargs['cwd'], entry.parent)
        state = read_json(self.comfy.state)
        self.assertNotEqual(state['launcher_instance'], state['listener_instance'])

    def test_exited_launcher_and_restarted_bridge_share_failure(self):
        self.spawn.side_effect = None
        self.spawn.return_value = self.child
        self.child.poll.return_value = 7
        with self.assertRaisesRegex(BackendUnavailable, 'code 7'):
            self.comfy.ensure()
        self.info.return_value = Process(42, 2222, self.root / 'unrelated.exe')  # reused PID
        second = WindowsGenerationRuntime(self.backend)
        with self.assertRaisesRegex(BackendUnavailable, 'code 7'):
            second.require_ready(None)
        self.assertIn('code 7', self.comfy.log.read_text())
        self.assertEqual(read_json(self.comfy.state)['phase'], 'failed')
        self.spawn.assert_called_once()
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_observed_manual_recovery_allows_start_on_the_next_outage(self):
        command, _ = self.comfy._command()
        write_json(self.comfy.state, {'phase': 'failed', 'command': command, 'port': 8188,
                                      'retry_after': time.time() + 60, 'error': 'earlier launch failed'})
        self.listener.return_value = self.owner
        self.assertEqual(self.comfy.ensure(), self.owner.identity)
        self.assertEqual(read_json(self.comfy.state)['phase'], 'ready')
        self.listener.return_value = None
        self.assertEqual(WindowsGenerationRuntime(self.backend).comfy.ensure(), self.owner.identity)
        self.spawn.assert_called_once()

    def test_corrupt_record_reports_unavailability_without_launching(self):
        command, _ = self.comfy._command()
        write_json(self.comfy.state, {'phase': 'starting', 'command': command})
        with self.assertRaisesRegex(BackendUnavailable, 'Invalid ComfyUI startup record'):
            self.comfy.ensure()
        self.spawn.assert_not_called()

    def test_listener_replaced_during_input_preparation_blocks_prompt(self):
        self.listener.return_value = self.owner
        with self.runtime.submitting('test', None) as instance:
            with patch.object(self.runtime, 'instance', return_value='windows:42:9999'):
                with self.assertRaisesRegex(BackendUnavailable, 'changed before prompt submission'):
                    self.runtime.protect_prompt('image', 'test', 'test-prompt', instance)
        self.spawn.assert_not_called()

    def test_deadline_retains_slow_child_and_late_readiness_is_reused(self):
        self.spawn.side_effect = None
        self.spawn.return_value = self.child
        self.comfy.timeout = 1
        with self.assertRaisesRegex(BackendUnavailable, 'Timed out.*8188'):
            self.comfy.ensure()
        self.listener.return_value = self.owner
        self.assertEqual(WindowsGenerationRuntime(self.backend).comfy.ensure(), self.owner.identity)
        self.spawn.assert_called_once()
        self.child.terminate.assert_not_called()
        self.child.kill.assert_not_called()

    def test_slow_manual_start_and_listener_replacement(self):
        self.inventory.return_value = True
        self.listener.side_effect = [None, None, None, self.owner, self.owner]
        self.assertEqual(self.comfy.ensure(), self.owner.identity)
        self.comfy.auto = False
        self.listener.side_effect = [self.owner, Process(self.owner.pid, 999, self.owner.image)]
        with self.assertRaisesRegex(BackendUnavailable, 'changed during'):
            self.comfy.ensure()
        self.spawn.assert_not_called()

    def test_manual_start_binds_during_port_check_before_its_api_is_ready(self):
        self.free.side_effect = PermissionError('port just bound')
        self.listener.side_effect = [None, None, self.owner, self.owner, self.owner]
        self.http.side_effect = [TimeoutError(), self.api_reply('/system_stats'), self.api_reply('/prompt')]
        self.assertEqual(self.comfy.ensure(), self.owner.identity)
        self.spawn.assert_not_called()

    def test_launch_permission_error_is_recorded_for_the_queue_and_operator(self):
        self.spawn.side_effect = PermissionError('CreateProcess access denied')
        with self.assertRaisesRegex(BackendUnavailable, 'CreateProcess access denied'):
            self.comfy.ensure()
        self.assertEqual(read_json(self.comfy.state)['phase'], 'failed')
        self.assertIn('access denied', self.comfy.log.read_text())
        with self.assertRaisesRegex(BackendUnavailable, 'CreateProcess access denied'):
            WindowsGenerationRuntime(self.backend).require_ready(None)
        self.spawn.assert_called_once()

    def test_crashed_starter_leaves_a_bounded_reservation(self):
        command, _ = self.comfy._command()
        write_json(self.comfy.state, {'phase': 'starting', 'command': command, 'retry_after': time.time() + 60})
        self.listener.side_effect = [None, None, None, self.owner, self.owner]
        self.assertEqual(self.comfy.ensure(), self.owner.identity)
        self.spawn.assert_not_called()

    def test_concurrent_demand_rechecks_readiness_under_the_startup_lock(self):
        gate = threading.Lock()
        self.lock.side_effect = lambda python, timeout: gate
        def slow_launch(*args, **kwargs):
            time.sleep(.05)
            return self.launch(*args, **kwargs)
        self.spawn.side_effect = slow_launch
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: WindowsGenerationRuntime(self.backend).comfy.ensure(), range(6)))
        self.assertEqual(results, [self.owner.identity] * 6)
        self.spawn.assert_called_once()

    def test_shared_image_queue_cold_dispatch_and_idempotent_result(self):
        # Exercise the same queue, compiler and result verification as the Windows gateway.
        from PIL import Image
        config = self.root / 'settings.toml'
        config.write_text(f'base_url = "{self.backend.client.base_url}"\n'
                          f'data_dir = {json.dumps(str(self.backend.data))}\n'
                          'request_timeout = 3\npoll_interval = 0\nwait_timeout = 30\n'
                          '[service]\n'
                          f'comfy_dir = {json.dumps(str(self.comfy.comfy))}\n'
                          f'windows_args = {json.dumps(self.comfy.service["windows_args"])}\n'
                          '[retention]\nauto_cleanup = false\n')
        self.enterContext(patch.dict(os.environ, {'COMFY_BRIDGE_CONFIG': str(config)}))
        self.enterContext(patch('comfy_workflow_api.platforms.windows.listener_identity',
                                side_effect=lambda _: self.listener.return_value.identity if self.listener.return_value else None))
        from comfy_workflow_api.platforms import windows_host
        from comfy_workflow_api.settings import load_settings
        self.enterContext(patch('comfy_workflow_api.settings.host', windows_host))
        fixture = (ROOT / 'examples' / 'robot.png').read_bytes()
        prompts = []
        def respond(path, method='GET', body=None, **kwargs):
            if (method, path) == ('POST', '/prompt'):
                prompts.append(body['prompt_id'])
                return {'prompt_id': body['prompt_id']}
            if prompts and path == '/history/' + prompts[0]:
                image = {'filename': 'robot.png', 'subfolder': '', 'type': 'output'}
                return {prompts[0]: {'status': {'completed': True, 'status_str': 'success'},
                                     'outputs': {'save': {'images': [image]}}}}
            if path == '/queue':
                return {'queue_running': [], 'queue_pending': []}
            if path.startswith('/view?'):
                return fixture
            return self.api_reply(path)
        self.http.side_effect = respond
        api = WorkflowAPI(ROOT, client=self.backend.client, runtime_factory=WindowsGenerationRuntime)
        jobs = image_queue(api, None)
        task = str(uuid.uuid4())
        self.assertEqual(jobs.submit(task, 'A geometric robot')['state'], 'pending')
        self.spawn.assert_not_called()
        jobs.tick()
        jobs.tick()
        self.assertEqual(jobs.submit(task, 'A geometric robot')['state'], 'completed')
        metadata, png = jobs.result(task)
        self.assertEqual(png, fixture)
        with Image.open(io.BytesIO(png)) as result:
            result.load()
            self.assertEqual(result.format, 'PNG')
        self.assertEqual(metadata['task_id'], task)
        self.assertEqual(len(prompts), 1)
        self.spawn.assert_called_once()

        with config.open('a') as f:
            f.write('[environment_monitor]\nauto_start = false\n')
        self.assertFalse(load_settings(ROOT)['environment_monitor']['auto_start'])


def isolated_runtime(root, port, name, script):
    context = backend(root, port)
    context.data = root / name
    service = context.settings['service']
    service['startup_timeout_seconds'] = 30
    if script:
        service.pop('windows_args')
        service['run_script'] = str(root / 'portable' / 'existing launcher.cmd')
    # Exercise native process creation with the test interpreter and a synthetic main.py.
    service['windows_python'] = str(Path(sys._base_executable).resolve())
    return WindowsGenerationRuntime(context)


def isolated_ensure(root, port, name, script):
    return isolated_runtime(root, port, name, script).comfy.ensure()


@unittest.skipUnless(os.name == 'nt', 'Requires Windows TCP ownership and CreateProcess')
class NativeEnsureTests(unittest.TestCase):
    def exercise(self, script):
        with tempfile.TemporaryDirectory(prefix='Bridge ensure ') as folder:
            root = Path(folder)
            comfy = root / 'portable' / 'ComfyUI'
            comfy.mkdir(parents=True)
            (comfy / 'main.py').write_text(dedent("""\
                from http.server import BaseHTTPRequestHandler, HTTPServer
                import json, os, sys, time
                from pathlib import Path
                home = Path(__file__).resolve().parent
                with (home / 'launches').open('a') as f:
                    print(os.getpid(), file=f)
                class Handler(BaseHTTPRequestHandler):
                    def do_GET(self):
                        payload = {'/system_stats': {'system': {'comfyui_version': 'fixture'}},
                                   '/history?max_items=1': {},
                                   '/queue': {'queue_running': [], 'queue_pending': []},
                                   '/prompt': {'exec_info': {'queue_remaining': 0}}}
                        if self.path not in payload:
                            self.send_error(404)
                            return
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(json.dumps(payload[self.path]).encode())
                with HTTPServer(('127.0.0.1', int(sys.argv[sys.argv.index('--port') + 1])), Handler) as server:
                    server.timeout = .1
                    until = time.monotonic() + 60
                    while not (home / 'stop').exists() and time.monotonic() < until:
                        server.handle_request()
                """), encoding='utf-8')
            with socket.socket() as available:
                available.bind(('127.0.0.1', 0))
                port = available.getsockname()[1]
            (comfy.parent / 'existing launcher.cmd').write_text(
                f'@echo off\n"%BRIDGE_TEST_PYTHON%" -u -s "%~dp0ComfyUI\\main.py" --port {port}\n', encoding='ascii')
            command = ('from test_ensure import isolated_ensure; from pathlib import Path; import sys; '
                       'print(isolated_ensure(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]=="cmd"))')
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent),
                       BRIDGE_TEST_PYTHON=sys._base_executable)

            def demand(name):
                return subprocess.check_output(
                    [sys.executable, '-B', '-c', command, str(root), str(port), name, 'cmd' if script else 'direct'],
                    env=env, text=True, timeout=45).strip()

            try:
                with ThreadPoolExecutor(2) as pool:
                    a, b = list(pool.map(demand, ('bridge-a', 'bridge-b')))
                # Both initiating processes have exited. Inspect from an independent process.
                self.assertEqual(a, b)
                self.assertEqual(a, listener_identity(port))
                self.assertEqual(demand('bridge-c'), a)
                self.assertEqual(Client(f'http://127.0.0.1:{port}').request('/prompt')['exec_info']['queue_remaining'], 0)
                self.assertEqual((comfy / 'launches').read_text().splitlines(), [a.split(':')[1]])
                records = list(root.glob('bridge-*/windows-comfyui/startup.json'))
                self.assertEqual(len(records), 1)
                self.assertEqual(read_json(records[0])['listener_instance'], a)
                self.assertIn('GET /system_stats', records[0].with_name('startup.log').read_text())
                # Only the data directory that launched the listener can retire it.
                from comfy_workflow_api.workflows.image_jobs.store import ImageJobStore
                data = records[0].parents[1]
                (data / 'image-jobs').mkdir()
                ImageJobStore(data / 'image-jobs')
                runtime = isolated_runtime(root, port, data.name, script)
                runtime.idle.seconds = 1
                runtime.idle.poll(native=False)
                time.sleep(1.1)
                runtime.idle.poll(native=False)
                self.assertEqual(read_json(records[0])['phase'], 'idle_stopped')
                self.assertIsNone(listener_identity(port))
                self.assertNotEqual(demand(data.name), a)
                self.assertEqual(len((comfy / 'launches').read_text().splitlines()), 2)
            finally:
                (comfy / 'stop').touch()
                # Only the temporary listener understands this marker. Wait for log handles too.
                records = [read_json(p) for p in root.glob('bridge-*/windows-comfyui/startup.json')]
                for record in records:
                    for identity in (record.get('listener_instance'), record.get('launcher_instance')):
                        if identity:
                            deadline = time.monotonic() + 8
                            while (p := process_info(int(identity.split(':')[1]))) and p.identity == identity:
                                self.assertLess(time.monotonic(), deadline, 'Disposable test process did not exit')
                                time.sleep(.1)

    def test_native_portable_argv_two_processes_and_reuse(self):
        self.exercise(script=False)

    def test_native_batch_two_processes_and_reuse(self):
        self.exercise(script=True)


if __name__ == '__main__':
    unittest.main()
