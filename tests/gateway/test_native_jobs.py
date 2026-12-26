from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import Mock, patch

from comfy_workflow_api.backend import BackendUnavailable, ExternalGpuBusy
from comfy_workflow_api.gateway.dispatch import dispatch_tick, gpu_slot
from comfy_workflow_api.gateway.native.jobs import JobError, Jobs
from comfy_workflow_api.gateway.worker import run_worker


class TaskRunner:
    workflow = 'example'
    version = 'test-snapshot'

    def __init__(self, root):
        self.root = root
        self.dispatched = []
        self.state = 'submitted'
        self.available = True

    def normalize(self, payload):
        return {'prompt': payload['prompt']}, {'frame': payload['frame'].encode()}

    def prepare_submission(self, payload, inputs):
        return payload, inputs

    def check_admission(self, payload):
        pass

    def validate_submission(self, payload, inputs):
        pass

    def status_context(self, payload):
        return {}

    def start(self, row, payload, inputs, slot):
        if not self.available:
            raise BackendUnavailable('Backend is not ready')
        self.dispatched.append((row['task_id'], payload, inputs, row['seed']))

    def status(self, task_id):
        return {'state': self.state}

    def result(self, task_id, receipt):
        data = b'synthetic fixture'
        self.result_path(task_id).write_bytes(data)
        return {'bytes': len(data), 'sha256': sha256(data).hexdigest()}

    def result_path(self, task_id):
        return self.root / (task_id + '.mp4')


class NativeJobsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner = TaskRunner(self.root)
        self.jobs = Jobs(self.root, [self.runner], 2)
        self.images = Mock()
        self.images.pending_created.return_value = None

    def submit(self, key='one', frame='png'):
        return self.jobs.submit(key, 'example', {'prompt': 'Synthetic cube', 'frame': frame})

    def test_restart_and_fifo_while_backend_is_unavailable(self):
        one, two = self.submit(), self.submit('two')
        self.runner.available = False
        dispatch_tick(self.images, self.jobs)
        self.assertEqual(self.jobs.status(one['task_id'])['error_code'], 'backend_unavailable')
        self.assertEqual(self.runner.dispatched, [])
        self.jobs = Jobs(self.root, [self.runner], 2)
        self.runner.available = True
        dispatch_tick(self.images, self.jobs)
        dispatch_tick(self.images, self.jobs)
        self.assertEqual([job[0] for job in self.runner.dispatched], [one['task_id'], two['task_id']])

    def test_external_activity_rejects_new_and_waiting_jobs_with_the_same_code(self):
        environment = Mock()
        self.jobs = Jobs(self.root, [self.runner], 2, environment=environment)
        posted, waiting = self.submit(), self.submit('two')
        dispatch_tick(self.images, self.jobs)
        environment.require_gpu_available.side_effect = ExternalGpuBusy()
        environment.require_dispatch.side_effect = ExternalGpuBusy()
        environment.external_error.return_value = {'code': ExternalGpuBusy.code, 'observed_at': 'observed'}
        with self.assertRaises(JobError) as error:
            self.submit('three')
        self.assertEqual((error.exception.status, error.exception.code), (503, ExternalGpuBusy.code))
        dispatch_tick(self.images, self.jobs)
        self.assertEqual(self.submit()['task_id'], posted['task_id'])
        status = self.jobs.status(posted['task_id'])
        self.assertEqual(status['state'], 'submitted')
        self.assertEqual(status['environment_error']['code'], ExternalGpuBusy.code)
        self.assertEqual(self.jobs.status(waiting['task_id'])['error_code'], ExternalGpuBusy.code)
        self.assertEqual(len(self.runner.dispatched), 1)

    def test_standalone_worker_dispatches_existing_native_queue_without_http(self):
        task = self.submit()
        config = self.root/'worker.toml'
        config.write_text('data_dir="."\nbase_url="http://127.0.0.1:1"\nrequest_timeout=1\n'
                          'poll_interval=0.01\nwait_timeout=2\n[retention]\nauto_cleanup=false\n'
                          '[omni]\nenabled=true\ngpu_pci="0000:00:00.0"\n')
        stop = Event()
        with patch.dict(os.environ, {'COMFY_BRIDGE_CONFIG': str(config)}), \
                patch('comfy_workflow_api.workflows.h3_omni.multiref.OmniMultirefRunner',
                      return_value=Mock(workflow='fixture-multiref')), \
                patch('comfy_workflow_api.workflows.h3_omni.runner.OmniRunner', return_value=self.runner), \
                patch('comfy_workflow_api.gateway.worker.WorkerControl.record'), \
                patch('comfy_workflow_api.gateway.worker.EnvironmentMonitor'), \
                patch.object(stop, 'wait', side_effect=lambda _: stop.set()):
            run_worker(self.root, stop)
        self.assertEqual([row[0] for row in self.runner.dispatched], [task['task_id']])
        self.assertEqual(self.jobs.status(task['task_id'])['state'], 'dispatching')

    def test_legacy_keys_are_shared_without_choosing_between_duplicate_tasks(self):
        first = self.submit('shared')
        with self.jobs.store.transaction() as db:
            db.execute("UPDATE jobs SET owner='legacy'")
        self.assertEqual(self.submit('shared'), first)
        second = self.submit('second')
        with self.jobs.store.transaction() as db:
            db.execute("UPDATE jobs SET request_key='shared' WHERE task_id=?", (second['task_id'],))
        self.assertCountEqual(self.jobs.list(20, 2**63-1, 'shared')['items'], [first, second])
        with self.assertRaises(JobError) as conflict:
            self.submit('shared')
        self.assertEqual(conflict.exception.code, 'request_conflict')
        self.assertEqual(self.jobs.status(first['task_id'])['state'], 'queued')

    def test_idempotency_capacity_and_cancel(self):
        one = self.submit()
        self.assertEqual(one, self.submit())
        for operation, code in (
            (lambda: self.submit(frame='another'), 'request_conflict'),
            (lambda: self.jobs.status('missing'), 'task_not_found'),
        ):
            with self.assertRaises(JobError) as raised:
                operation()
            self.assertEqual(raised.exception.code, code)
        two = self.submit('two')
        with self.assertRaises(JobError) as raised:
            self.submit('three')
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(self.jobs.cancel(two['task_id'])['state'], 'cancelled')
        self.assertEqual(self.submit('two')['state'], 'cancelled')
        dispatch_tick(self.images, self.jobs)
        with self.assertRaises(JobError):
            self.jobs.cancel(one['task_id'])
        self.assertEqual(self.jobs.list(1, 2**63-1, 'two')['items'][0]['task_id'], two['task_id'])
        self.assertNotIn('payload', self.jobs.list(1, 2**63-1, None)['items'][0])

    def test_concurrent_inspection_replays_the_same_persisted_task(self):
        inspecting = Barrier(2, timeout=5)
        self.runner.validate_submission = lambda payload, inputs: inspecting.wait()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.submit)
            second = pool.submit(self.submit)
            task = first.result(timeout=6)
            self.assertEqual(second.result(timeout=6), task)
        self.assertEqual(self.jobs.list(2, 2**63-1, None)['items'], [task])

    def test_uncertain_ack_uses_status_and_same_result(self):
        one = self.submit()
        dispatch_tick(self.images, self.jobs)
        self.runner.state = 'unknown'
        dispatch_tick(self.images, self.jobs)
        self.assertEqual(self.jobs.status(one['task_id'])['state'], 'unknown')
        self.jobs = Jobs(self.root, [self.runner], 2)
        with self.jobs.store.transaction() as db:
            db.execute('UPDATE jobs SET next_check=0')
        self.runner.state = 'collecting'
        dispatch_tick(self.images, self.jobs)
        first = self.jobs.result(one['task_id'])
        second = self.jobs.result(one['task_id'])
        self.assertEqual(first, second)
        self.assertEqual(len(self.runner.dispatched), 1)

    def test_existing_gpu_lock_defers_both_dispatchers(self):
        self.submit()
        self.images.pending_created.return_value = 0
        with gpu_slot(self.jobs.slot):
            dispatch_tick(self.images, self.jobs)
        self.images.observe_next.assert_called_once_with()
        self.images.dispatch_next.assert_not_called()
        self.assertEqual(self.runner.dispatched, [])

    def test_observation_precedes_dispatch_and_native_wins_a_tie(self):
        task = self.submit()
        calls = []
        self.images.observe_next.side_effect = lambda: calls.append('observe images')
        self.jobs.observe_next = Mock(side_effect=lambda: calls.append('observe native'))
        self.images.pending_created.return_value = task['created']
        original = self.runner.start

        def record_dispatch(*args):
            calls.append('dispatch native')
            original(*args)

        self.runner.start = record_dispatch
        dispatch_tick(self.images, self.jobs)
        self.assertEqual(calls, ['observe images', 'observe native', 'dispatch native'])
        self.images.dispatch_next.assert_not_called()

    def test_guarded_child_keeps_gpu_slot_after_the_parent_closes_it(self):
        with gpu_slot(self.jobs.slot) as slot:
            child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.buffer.read(1)'],
                                     stdin=subprocess.PIPE, pass_fds=(slot.fileno(),))
        with child:
            try:
                with gpu_slot(self.jobs.slot, shared=True) as blocked:
                    self.assertIsNone(blocked)
                with gpu_slot(self.jobs.slot) as blocked:
                    self.assertIsNone(blocked)
            finally:
                child.communicate(input=b'x', timeout=5)
        self.assertEqual(child.returncode, 0)
        with gpu_slot(self.jobs.slot) as available:
            self.assertIsNotNone(available)
