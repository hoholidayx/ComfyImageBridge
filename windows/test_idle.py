"""Idle shutdown contracts using disposable SQLite queues and a simulated Windows listener."""
from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_ensure import backend
from comfy_workflow_api.platforms import windows_idle as idle, windows_process as processes
from comfy_workflow_api.platforms.windows import WindowsGenerationRuntime
from comfy_workflow_api.storage import read_json, write_json


class IdleTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.backend = backend(root)
        self.runtime = WindowsGenerationRuntime(self.backend)
        self.idle = self.runtime.idle
        self.assertEqual(self.idle.seconds, 3600)
        self.idle.seconds = 1800
        self.comfy = c = self.runtime.comfy
        c.python.parent.mkdir(parents=True)
        c.python.touch()
        c.comfy.mkdir()
        (c.comfy / 'main.py').touch()
        self.owner = processes.Process(42, 1234, c.python)
        command, cwd = c._command()
        self.record = dict(phase='ready', retry_after=0, port=c.port, pid=self.owner.pid, command=command,
                           cwd=str(cwd), listener_instance=self.owner.identity, launcher_instance=self.owner.identity)
        write_json(c.state, self.record)
        for name in ('image-jobs', 'gateway'):
            folder = self.backend.data / name
            folder.mkdir()
            with closing(sqlite3.connect(folder / 'jobs.sqlite3')) as db:
                db.execute('CREATE TABLE jobs(state TEXT, next_check REAL)')
        self.listener = self.enterContext(patch.object(idle, 'listener_process', return_value=self.owner))
        self.info = self.enterContext(patch.object(idle, 'process_info', return_value=self.owner))
        self.enterContext(patch.object(idle, 'startup_mutex', return_value=nullcontext()))
        self.stop = self.enterContext(patch.object(idle, 'stop_listener'))
        self.clock = self.enterContext(patch.object(idle, 'time'))
        self.responses = {'/prompt': {'exec_info': {'queue_remaining': 0}}, '/history?max_items=1': {},
                          '/queue': {'queue_running': [], 'queue_pending': []}}
        c.client.request = Mock(side_effect=lambda path, **kwargs: self.responses[path])

    def tick(self, at):
        self.clock.monotonic.return_value = at
        self.idle.poll(native=True)

    def test_hour_and_configured_override(self):
        self.idle = WindowsGenerationRuntime(self.backend).idle
        self.tick(0)
        self.tick(3585)
        self.stop.assert_not_called()
        self.tick(3600)
        self.stop.assert_called_once()
        self.comfy.service['idle_stop_seconds'] = 60
        self.assertEqual(WindowsGenerationRuntime(self.backend).idle.seconds, 60)

    def test_threshold_and_once_only(self):
        self.tick(0)
        self.tick(1785)
        self.stop.assert_not_called()
        self.tick(1800)
        self.tick(3600)
        self.stop.assert_called_once_with(self.owner, 8188)
        self.assertIn('idle_stopped_at', read_json(self.comfy.state))

    def test_auto_disabled_or_zero_and_invalid_config(self):
        self.comfy.auto = False
        self.tick(0)
        self.comfy.auto = True
        self.idle.seconds = 0
        self.tick(1800)
        self.listener.assert_not_called()
        for value in (True, -1, 1.5):
            self.comfy.service['idle_stop_seconds'] = value
            with self.assertRaises(ValueError):
                WindowsGenerationRuntime(self.backend)

    def test_active_and_completed_between_polls(self):
        self.tick(0)
        with self.runtime.accepting('task'):
            self.tick(1800)
        self.tick(1815)
        self.responses['/history?max_items=1'] = {'short-job': {}}
        self.tick(3615)
        self.responses['/prompt']['exec_info']['queue_remaining'] = 1
        self.tick(5415)
        self.responses['/prompt']['exec_info']['queue_remaining'] = 0
        self.tick(5430)
        self.stop.assert_not_called()
        self.tick(7230)
        self.stop.assert_called_once()

    def test_bridge_queues_and_missing_db(self):
        for name, states in [('image-jobs', ('pending', 'submitting', 'queued', 'running', 'submission_uncertain')),
                             ('gateway', ('queued', 'dispatching', 'submitted', 'running', 'collecting', 'unknown'))]:
            path = self.backend.data / name / 'jobs.sqlite3'
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                for state in states:
                    db.execute('INSERT INTO jobs VALUES (?, 0)', (state,))
                    self.assertIsNone(self.idle._sample(True))
                    db.execute('DELETE FROM jobs')
        self.tick(0)
        path.unlink()
        self.tick(1800)
        self.stop.assert_not_called()

    def test_manual_changed_pid_or_command(self):
        self.tick(0)
        self.comfy.state.unlink()
        self.tick(1800)
        write_json(self.comfy.state, self.record)
        self.tick(1815)
        self.listener.return_value = processes.Process(42, 9999, self.comfy.python)
        self.tick(3615)
        self.listener.return_value = self.owner
        self.tick(3630)
        write_json(self.comfy.state, self.record | {'command': ['different']})
        self.tick(5430)
        self.stop.assert_not_called()

    def test_final_race_with_new_work(self):
        self.tick(0)
        def arriving(*args):
            with self.runtime.accepting('new'):
                pass
            return True
        with patch.object(idle, 'launched_server', side_effect=arriving):
            self.tick(1800)
        self.stop.assert_not_called()

    def test_final_queue_refusal_or_probe_error(self):
        for i, queue in enumerate(({}, {'queue_running': [1]}, {'queue_running': [], 'queue_pending': [1]})):
            self.tick(i * 2000)
            self.responses['/queue'] = queue
            self.tick(i * 2000 + 1800)
        self.tick(6000)
        self.comfy.client.request.side_effect = TimeoutError('probe timeout')
        self.tick(7800)
        self.stop.assert_not_called()

    def test_script_without_proven_parentage_is_preserved(self):
        launcher = processes.Process(33, 1100, self.comfy.python.parent / 'cmd.exe')
        self.info.return_value = launcher
        write_json(self.comfy.state, self.record | dict(pid=launcher.pid, launcher_instance=launcher.identity))
        with patch.object(idle, 'launched_server', return_value=False) as lineage:
            self.tick(0)
            self.tick(1800)
            lineage.assert_called_once_with(self.owner, launcher)
        self.stop.assert_not_called()

    def test_handle_pinned_before_identity_recheck(self):
        with patch.dict(sys.modules, {'_winapi': Mock()}) as modules:
            win = modules['_winapi']
            with patch.object(processes, 'listener_process', return_value=None), self.assertRaises(OSError):
                processes.stop_listener(self.owner, 8188)
            win.TerminateProcess.assert_not_called()
            win.CloseHandle.assert_called_once_with(win.OpenProcess.return_value)
