from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import shutil
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from comfy_workflow_api import WorkflowAPI
from comfy_workflow_api.gateway.native.jobs import JobError, Jobs
from comfy_workflow_api.operations.power import cycle, gate, guard
from comfy_workflow_api.queue_demand import protects_work, startup_demand
from comfy_workflow_api.storage import read_json, write_json
from comfy_workflow_api.workflows.image_jobs.service import ImageJobError, ImageJobs
from support.fixtures import FakeComfyUI, ROOT


class QueueAdmissionTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(ROOT / 'config', root / 'config')
        self.api = WorkflowAPI(root, client=FakeComfyUI())
        self.api.settings['sleep_guard']['enabled'] = False
        self.enterContext(patch.object(gate, 'boot_id', return_value='test-boot'))
        self.manager = Mock()
        self.manager.status.return_value = {'owned_process_running': False, 'listeners': []}
        self.images = ImageJobs(self.api, readiness=lambda: False, wait_for_environment=True)
        runner = Mock(spec=['workflow', 'version', 'normalize', 'prepare_submission', 'check_admission',
                            'validate_submission', 'status_context'], workflow='example', version='test')
        runner.prepare_submission.side_effect = lambda payload, inputs: (payload, inputs)
        runner.status_context.return_value = {}
        runner.normalize.side_effect = lambda payload: (payload, {})
        self.native = Jobs(self.api.data, [runner], 4, accepting=self.api.runtime.accepting)

    def submit(self, kind, key):
        if kind == 'image':
            return self.images.submit(key, 'Draw a red square')
        return self.native.submit('owner', key, 'example', {'prompt': 'Square', 'frame': 'png'})

    def test_receiving_and_persisted_requests_each_prevent_sleep(self):
        for kind in ('image', 'native'):
            with self.subTest(kind=kind):
                key = str(uuid4())
                entered, release = Event(), Event()
                target = self.api.runtime if kind == 'image' else self.native
                original = target.accepting

                @contextmanager
                def pause(task_id):
                    with original(task_id):
                        entered.set()
                        self.assertTrue(release.wait(5))
                        yield

                with patch.object(target, 'accepting', pause), ThreadPoolExecutor(1) as pool:
                    result = pool.submit(self.submit, kind, key)
                    try:
                        self.assertTrue(entered.wait(5))
                        with self.assertRaisesRegex(gate.SleepPending, 'in flight'):
                            cycle.pre(self.api, self.manager)
                    finally:
                        release.set()
                    task = result.result(timeout=5)
                with self.assertRaisesRegex(gate.SleepPending, 'queued or dispatching'):
                    cycle.pre(self.api, self.manager)
                if kind == 'image':
                    self.images.store.begin_submission(key, str(uuid4()), 0, [])
                else:
                    self.native.store.claim(task['task_id'])
                self.assertTrue(protects_work(self.api.data))
                with startup_demand(self.api.data) as created:
                    self.assertIsNotNone(created)
                if kind == 'image':
                    self.images.store.finish(key, 'failed', 'backend_unavailable', None, None, 4)
                else:
                    self.native.store.update(task['task_id'], 'failed', 'backend_unavailable', 0, None)
                self.assertFalse(protects_work(self.api.data))
        self.manager.execute.assert_not_called()

    def test_sleep_first_blocks_new_submissions_and_allows_replays(self):
        old_image, old_video = str(uuid4()), str(uuid4())
        self.submit('image', old_image)
        video = self.submit('native', old_video)
        self.images.store.finish(old_image, 'failed', 'backend_unavailable', None, None, 4)
        self.native.cancel('owner', video['task_id'])
        entered, release = Event(), Event()

        def pause(api):
            entered.set()
            self.assertTrue(release.wait(5))

        with patch.object(cycle, 'quiesce_gpu', pause), ThreadPoolExecutor(1) as pool:
            preparing = pool.submit(cycle.pre, self.api, self.manager)
            try:
                self.assertTrue(entered.wait(5))
                for kind, old, error in (('image', old_image, ImageJobError), ('native', old_video, JobError)):
                    self.assertIn(self.submit(kind, old)['state'], ('cancelled', 'failed'))
                    with self.assertRaises(error) as refused:
                        self.submit(kind, str(uuid4()))
                    self.assertEqual(refused.exception.code, 'backend_unavailable')
            finally:
                release.set()
            self.assertEqual(preparing.result(timeout=5)['phase'], 'sleeping')
        self.assertFalse(protects_work(self.api.data))

    def test_detached_guard_keeps_cold_demand_until_last_job_ends(self):
        job = self.submit('native', str(uuid4()))
        self.api.settings['sleep_guard'].update(idle_grace_seconds=0, poll_seconds=0)
        state = guard.home(self.api) / 'state.json'
        write_json(state, {'token': 'guard', 'supervisor': {'pid': 8}})
        client = Mock()
        client.request.side_effect = ConnectionRefusedError

        def after_sample(_):
            self.assertTrue(read_json(state)['bridge_queue_active'])
            self.native.cancel('owner', job['task_id'])

        with patch.object(guard, 'matches', return_value=True), patch.object(guard, 'identity', return_value={'pid': 8}), \
             patch.object(guard, 'Client', return_value=client), \
             patch.object(guard.signal, 'signal'), patch.object(guard.time, 'sleep', side_effect=after_sample) as wait:
            guard.worker(self.api, 'guard')
        wait.assert_called_once()
        self.assertEqual(read_json(state)['reason'], 'queue_empty_and_no_requests')

    def test_start_decision_serializes_with_wal_writers_in_both_queues(self):
        image, video = self.submit('image', str(uuid4())), self.submit('native', str(uuid4()))
        stores = (self.images.store, self.native.store)
        for store in stores:
            with store.transaction() as db:
                self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        with startup_demand(self.api.data, reserve=True) as created:
            self.assertIsNotNone(created)
            for store in stores:
                with store.transaction() as db:
                    db.execute('PRAGMA busy_timeout=0')
                    with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                        db.execute('BEGIN IMMEDIATE')
        self.native.cancel('owner', video['task_id'])
        self.images.store.finish(image['task_id'], 'failed', 'backend_unavailable', None, None, 4)
        with startup_demand(self.api.data, reserve=True) as created:
            self.assertIsNone(created)

    def test_worker_recovers_inhibitor_for_queue_left_by_previous_session(self):
        job = self.submit('native', str(uuid4()))
        self.api.settings['sleep_guard']['enabled'] = True
        epoch = gate.admission_epoch(self.api)
        with patch.object(guard, 'policy_for', return_value='logind'), patch.object(guard, 'start') as start:
            guard.maintain_queue(self.api, epoch)
            start.assert_called_once_with(self.api, policy='logind')
            write_json(guard.home(self.api) / 'state.json', {'phase': 'watching', 'supervisor': {}, 'worker': {}})
            with patch.object(guard, 'matches', return_value=True):
                guard.maintain_queue(self.api, epoch)
            self.native.cancel('owner', job['task_id'])
            guard.maintain_queue(self.api, epoch)
            self.assertEqual(start.call_count, 1)
