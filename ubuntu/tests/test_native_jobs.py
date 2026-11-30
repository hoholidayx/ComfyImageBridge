from contextlib import nullcontext
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from uuid import uuid4

from comfy_workflow_api.backend import BackendBusy
from comfy_workflow_api.gateway.jobs import JobError, Jobs, gpu_slot
from comfy_workflow_api.workflows.h3_omni.compiler import compile_graph, snapshot


class TaskRunner:
    workflow = 'example'
    version = 'test-snapshot'

    def __init__(self, root):
        self.root = root
        self.dispatched = []
        self.state = 'submitted'
        self.busy = False

    def normalize(self, payload):
        return {'prompt': payload['prompt']}, {'frame': payload['frame'].encode()}

    def start(self, row, payload, inputs, slot):
        if self.busy:
            raise BackendBusy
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
        self.images.next_job.return_value = None

    def submit(self, key='one', owner='client', frame='png'):
        return self.jobs.submit(owner, key, 'example', {'prompt': 'Synthetic cube', 'frame': frame})

    def test_restart_and_fifo_after_busy(self):
        one, two = self.submit(), self.submit('two')
        self.runner.busy = True
        self.jobs.tick(self.images)
        self.assertEqual(self.jobs.status('client', one['task_id'])['error_code'], 'gpu_busy')
        self.assertEqual(self.runner.dispatched, [])
        self.jobs = Jobs(self.root, [self.runner], 2)
        self.runner.busy = False
        self.jobs.tick(self.images)
        self.jobs.tick(self.images)
        self.assertEqual([job[0] for job in self.runner.dispatched], [one['task_id'], two['task_id']])

    def test_idempotency_ownership_capacity_and_cancel(self):
        one = self.submit()
        self.assertEqual(one, self.submit())
        for operation, code in (
            (lambda: self.submit(frame='another'), 'request_conflict'),
            (lambda: self.jobs.status('other', one['task_id']), 'task_not_found'),
        ):
            with self.assertRaises(JobError) as raised:
                operation()
            self.assertEqual(raised.exception.code, code)
        two = self.submit('two')
        with self.assertRaises(JobError) as raised:
            self.submit('three')
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(self.jobs.cancel('client', two['task_id'])['state'], 'cancelled')
        self.assertEqual(self.submit('two')['state'], 'cancelled')
        self.jobs.tick(self.images)
        with self.assertRaises(JobError):
            self.jobs.cancel('client', one['task_id'])
        self.assertEqual(self.jobs.list('client', 1, 2**63-1, 'two')['items'][0]['task_id'], two['task_id'])
        self.assertNotIn('payload', self.jobs.list('client', 1, 2**63-1, None)['items'][0])

    def test_uncertain_ack_uses_status_and_same_result(self):
        one = self.submit()
        self.jobs.tick(self.images)
        self.runner.state = 'unknown'
        self.jobs.tick(self.images)
        self.assertEqual(self.jobs.status('client', one['task_id'])['state'], 'unknown')
        self.jobs = Jobs(self.root, [self.runner], 2)
        with self.jobs._db() as db:
            db.execute('UPDATE jobs SET next_check=0')
        self.runner.state = 'collecting'
        self.jobs.tick(self.images)
        first = self.jobs.result('client', one['task_id'])
        second = self.jobs.result('client', one['task_id'])
        self.assertEqual(first, second)
        self.assertEqual(len(self.runner.dispatched), 1)

    def test_existing_gpu_lock_defers_both_dispatchers(self):
        self.submit()
        self.images.next_job.return_value = {'created': 0}
        with gpu_slot(self.jobs.slot):
            self.jobs.tick(self.images)
        self.images.tick.assert_called_once_with(pending=False)
        self.assertEqual(self.runner.dispatched, [])


class OmniSnapshotTests(unittest.TestCase):
    def test_installed_graph_keeps_verified_hybrid_mapping(self):
        manifest, _ = snapshot()
        task_id = str(uuid4())
        graph = compile_graph(task_id, 'A blue cube <Picture 1>', 7, 'input/first.png', 'input/last.png')
        self.assertEqual(graph['1000']['inputs'], graph['1090']['inputs'])
        self.assertEqual(graph['1091']['inputs']['image'], 'input/last.png')
        self.assertEqual(graph['126']['inputs']['conditioning'], ['1101', 0])
        self.assertEqual(graph['129']['inputs']['noise_seed'], 7)
        self.assertEqual(graph['136']['inputs']['length'], manifest['frames'])
        self.assertEqual(graph['92']['inputs']['filename_prefix'], f'video/comfy-bridge-omni/{task_id}/clip')
        with self.assertRaises(ValueError):
            compile_graph(task_id, 'Missing <Picture 2>', 1, 'input/first.png', 'input/last.png')


@unittest.skipUnless(find_spec('mcp') is not None, 'requires the optional mcp extra')
class OmniWorkerTests(unittest.TestCase):
    def test_lost_submission_response_reconciles_once(self):
        from comfy_workflow_api.workflows.h3_omni.runner import OmniRunner
        from comfy_workflow_api.storage import write_json

        task_id = str(uuid4())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            api = Mock()
            api.data = root
            api.settings = {'omni': {'gpu_pci': '0000:03:00.0'}, 'wait_timeout': 1}
            api.runtime.submitting.side_effect = lambda *args: nullcontext()
            runner = OmniRunner(api)
            runner._require_ready = Mock()
            runner.client.upload.side_effect = lambda source, task, name, namespace: f'{namespace}/{task}/{name}.png'
            source = b'fixture'
            filename = sha256(source).hexdigest() + '.png'
            scope = runner.scope(task_id)
            scope.mkdir()
            (scope / filename).write_bytes(source)
            graph = {'92': {}}
            write_json(scope / 'graph.json', graph)
            write_json(scope / 'receipt.json', {
                'state': 'staged', 'template_version': runner.version,
                'graph_sha256': sha256(b'{"92":{}}').hexdigest(), 'inputs': [filename, filename],
            })

            def request(path, method='GET', body=None, **options):
                if path.startswith('/view?'):
                    return source
                if path == '/prompt':
                    raise TimeoutError('ack lost after enqueue')
                if path.startswith('/history/'):
                    return {task_id: {'status': {'status_str': 'success', 'completed': True}, 'outputs': {'92': {'videos': [
                        {'type': 'output', 'subfolder': f'video/comfy-bridge-omni/{task_id}', 'filename': 'clip_001.mp4'},
                    ]}}}}
                raise AssertionError(path)

            runner.client.request.side_effect = request
            from unittest.mock import patch
            with patch('comfy_workflow_api.operations.thermal_guard.sample', return_value={
                'monotonic_s': 0, 'temperatures': {'junction': 60, 'edge': 50}, 'thermal_fresh': True,
                'MemAvailable': 2**30,
            }):
                runner.worker(task_id)
            self.assertEqual(runner.status(task_id)['state'], 'collecting')
            self.assertEqual(sum(call.args[0] == '/prompt' for call in runner.client.request.call_args_list), 1)
