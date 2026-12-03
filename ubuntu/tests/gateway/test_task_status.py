"""Offline contract tests with isolated job databases, a loopback Comfy socket and cloud doubles."""
from concurrent.futures import ThreadPoolExecutor
import json
from importlib.util import find_spec
from pathlib import Path
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from comfy_workflow_api.gateway.native.store import NativeJobStore
from comfy_workflow_api.task_status import Estimate, Observation, Progress, QueuePosition, store as observations
from comfy_workflow_api.task_status.cloud import CloudPoller, RemoteStatus, waiting_response
from comfy_workflow_api.task_status.comfy import ComfyEvents, PromptEvents, register
from comfy_workflow_api.task_status.estimates import historical
from comfy_workflow_api.task_status.queues import comfy_order
from comfy_workflow_api.task_status.view import status_detail
from comfy_workflow_api.workflows.image_jobs.store import ImageJobStore
from comfy_workflow_api.workflows.tts.store import Store as SpeechStore


def uuid():
    return str(uuid4())


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = self.data / 'image-jobs'
        home.mkdir()
        self.store = ImageJobStore(home)

    def image(self, task=None, at=100):
        task = task or uuid()
        with patch('time.time', return_value=at):
            self.store.accept(task, 'digest', '{}', [], 8, context={'kind': 'image'}, cohort=['fixture'])
        return task

    def view(self, task, at, environment=None):
        with self.store.transaction() as db:
            row = self.store._find(db, task)
            return status_detail(db, row, 'image', self.data, environment=environment, now=at)

    def test_legacy_missing_times_and_final_result_precedence(self):
        task = self.image()
        with self.store.transaction() as db:
            db.execute('DELETE FROM task_observations WHERE task_id=?', (task,))
            db.execute("UPDATE jobs SET state='completed',ended=110 WHERE task_id=?", (task,))
        view = self.view(task, 900)
        self.assertEqual(view['timing'], {'elapsed_seconds': 10, 'queued_seconds': None, 'running_seconds': None})
        self.assertEqual((view['phase'], view['freshness'], view['next_action']), ('ready', 'final', 'fetch_result'))
        self.assertIsNone(view['poll_after_seconds'])
        with self.store.transaction() as db:
            self.assertFalse(observations.publish(db, task, Observation('sampling', 112), executing=True))

    def test_store_opens_an_old_database_and_reconciliation_does_not_extend_running_time(self):
        home = self.data/'legacy-image-jobs'
        home.mkdir()
        with patch.object(observations, 'install'):
            old = ImageJobStore(home)
        task = uuid()
        with old.transaction() as db:
            db.execute("INSERT INTO jobs(task_id,fingerprint,state,created,prompt_id) VALUES(?,?,'running',?,?)",
                       (task, 'old-key', 100, uuid()))
        upgraded = ImageJobStore(home)
        with upgraded.transaction() as db:
            def detail(now):
                return status_detail(db, upgraded._find(db, task), 'image', self.data, now=now)
            self.assertEqual(detail(120)['freshness'], 'unknown')
            observations.observe(db, task, started=105, observed=110)
            upgraded.mark_observed(db, task, 'submission_uncertain', 'backend_status_unavailable', 115, None)
            last = detail(140)
            self.assertEqual(last['timing']['running_seconds'], 5)
            self.assertEqual((last['freshness'], last['next_action']), ('stale', 'inspect'))
            self.assertEqual(upgraded._find(db, task)['fingerprint'], 'old-key')

    def test_history_learns_once_from_verified_result_and_discards_invalidated_result(self):
        speech = SpeechStore(self.data/'tts-jobs')
        task = uuid()
        with patch('time.time', return_value=100):
            speech.accept(task, task, 1, 'cpu', None, 'a cube', None, 8, lambda: True)
        with patch('time.time', return_value=105):
            speech.claim(model_group=(4, 'synthetic-model'))
        with patch('time.time', return_value=116):
            speech.finish(task, wav=b'fixture', metadata={})
            speech.finish(task, wav=b'fixture', metadata={})
        with speech.db() as db:
            rows = db.execute('SELECT seconds,cohort FROM duration_samples').fetchall()
            self.assertEqual([r['seconds'] for r in rows], [11])
            self.assertNotIn('a cube', rows[0]['cohort'])
        speech.invalidate(task)
        with speech.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM duration_samples').fetchone()[0], 0)

    def test_cpu_queue_and_conditional_result_ready_eta(self):
        speech = SpeechStore(self.data/'tts-jobs')
        first, second = uuid(), uuid()
        for task, at in ((first, 100), (second, 102)):
            with patch('time.time', return_value=at):
                speech.accept(task, task, 1, 'breeze2-cpu', None, 'a cube', None, 8, lambda: True, model_group=[4])
        with patch('time.time', return_value=103):
            speech.claim()
            speech.heartbeat(first, 'synthesizing')
        self.image(at=99)
        with speech.db() as db:
            cohort = db.execute('SELECT cohort FROM task_observations WHERE task_id=?', (first,)).fetchone()[0]
            db.executemany('INSERT INTO duration_samples VALUES (?,?,?,NULL,?)',
                           [(uuid(), cohort, 20, i) for i in range(8)])
        with patch('time.time', return_value=108):
            running = speech.status(first, 3600)[1]
            waiting = speech.status(second, 3600)[1]
        self.assertEqual(running['phase'], 'synthesizing')
        self.assertIsNone(running['progress'])
        self.assertEqual(running['eta']['task']['min_seconds'], 15)
        self.assertEqual(waiting['queue'], {'scope': 'cpu', 'ahead': 1})
        self.assertEqual(waiting['eta']['task'], {'min_seconds': 35, 'max_seconds': 35,
                                                 'source': 'queue_history', 'sample_count': 8})
        self.assertIsNone(historical([20]*7, 0))
        self.assertIsNone(historical([20]*32, 21))
        with patch('time.time', return_value=122):
            stale = speech.status(first, 3600)[1]
        self.assertEqual(stale['freshness'], 'stale')
        self.assertIsNone(stale['eta']['task'])
        self.assertNotIn('a cube', json.dumps(waiting))

    def test_bridge_and_comfy_queue_order_and_unknown_ahead(self):
        (self.data/'gateway').mkdir()
        native = NativeJobStore(self.data/'gateway')
        first = self.image(at=90)
        target = self.image(at=100)
        video = uuid()
        with native.transaction() as db, patch('time.time', return_value=99):
            native.insert(db, video, 'private-owner', 'k', 'fp', 'video', 'v1', {}, 1, {}, {'kind': 'video'})
        prompt = uuid()
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET state='queued',prompt_id=? WHERE task_id=?", (prompt, first))
        external = uuid()
        order = comfy_order({'queue_running': [[0, external]], 'queue_pending': [[9, 'late'], [2, prompt]]})
        self.assertEqual(order, [external, prompt, 'late'])
        env = {'queue_order': order, 'confirmed_at': 102, 'comfy_state': 'ready'}
        self.assertEqual(self.view(first, 102, env)['queue'], {'scope': 'comfyui', 'ahead': 1})
        self.assertIsNone(self.view(first, 119, env)['queue']['ahead'])
        self.assertEqual(self.view(target, 102, env)['queue'], {'scope': 'bridge_gpu', 'ahead': 1})
        self.assertIsNone(self.view(target, 102, env)['eta']['task'])
        # Exactly one backend predecessor plus the earlier native admission. The
        # bridge count still covers only the dispatch queue.
        for owner in (self.store, native):
            with owner.transaction() as db:
                cohort = db.execute('SELECT cohort FROM task_observations LIMIT 1').fetchone()[0]
                db.executemany('INSERT INTO duration_samples VALUES (?,?,?,?,?)',
                               [(uuid(), cohort, 10, 2, i) for i in range(8)])
        view = self.view(target, 102, {**env, 'queue_order': [prompt]})
        self.assertEqual(view['eta']['task']['min_seconds'], 34)
        self.assertNotIn(video, json.dumps(view))
        with self.store.transaction() as db:
            observations.observe(db, target, reason='thermal_cooldown', observed=103)
        cooling = self.view(target, 104, env)
        self.assertEqual((cooling['phase'], cooling['reason_code']), ('waiting_backend', 'thermal_cooldown'))
        self.assertIsNone(cooling['eta']['task'])
        recovered = self.view(target, 106, {**env, 'confirmed_at': 105, 'startup_blocker': None, 'queue_order': [prompt]})
        self.assertEqual((recovered['phase'], recovered['reason_code']), ('queued', None))
        self.assertEqual(recovered['eta']['task']['min_seconds'], 34)

    def test_rate_scope_and_late_node_progress(self):
        events = PromptEvents({'a': 'sampling', 'b': 'decoding'})
        events.observe('executing', {'node': 'a'}, 100, 0)
        for i in range(1, 6):
            obs = events.observe('progress', {'node': 'a', 'value': i, 'max': 10}, 100+i, i)
        self.assertEqual(obs.phase_eta, Estimate(5, 5, 'step_rate', 4))
        reset = events.observe('progress', {'node': 'a', 'value': 1, 'max': 6}, 107, 7)
        self.assertIsNone(reset.phase_eta)
        decode = events.observe('executing', {'node': 'b'}, 108, 8)
        self.assertEqual(decode.phase, 'decoding')
        self.assertIsNone(decode.progress)
        self.assertIsNone(events.observe('progress', {'node': 'a', 'value': 5, 'max': 6}, 109, 9))

    def test_cloud_reports_use_the_same_view_and_respect_retry_after(self):
        task = self.image()
        provider = Mock()
        mapped = Observation('remote_rendering', 104, Progress.measured('frame', 3, 12),
                             phase_eta=Estimate.bounds(8, 16, 'provider'))
        provider.status.return_value = RemoteStatus('private-remote-id', mapped, retry_after_seconds=20)
        poller = CloudPoller(provider, 'private-remote-id')
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET state='running' WHERE task_id=?", (task,))
            observations.publish(db, task, waiting_response(100))
        self.assertEqual(self.view(task, 101)['phase'], 'waiting_provider')
        self.assertIsNone(self.view(task, 101)['progress'])
        self.assertEqual(poller.tick(104), mapped)
        with self.store.transaction() as db:
            self.assertTrue(observations.publish(db, task, mapped))
            self.assertFalse(observations.publish(db, task, waiting_response(102)))
        with ThreadPoolExecutor(2) as callers:
            views = list(callers.map(lambda _: self.view(task, 105), range(2)))
        self.assertEqual(views[0], views[1])
        self.assertEqual(views[0]['progress']['current'], 3)
        self.assertIsNone(views[0]['eta']['task'])
        self.assertEqual(views[0]['eta']['phase']['source'], 'provider')
        self.assertNotIn('private-remote', json.dumps(views))
        self.assertEqual(poller.tick(119), mapped)
        provider.status.assert_called_once_with('private-remote-id')
        poller.receive(RemoteStatus('other-job', waiting_response(122), 999), 122)
        self.assertEqual(poller.latest, mapped)
        stale = self.view(task, 125)
        self.assertEqual(stale['freshness'], 'stale')
        self.assertIsNone(stale['eta']['phase'])
        provider.status.return_value = RemoteStatus('private-remote-id', None, retry_after_seconds=30)
        self.assertEqual(poller.tick(125), mapped)
        self.assertEqual(poller.next_poll, 155)
        self.assertEqual(provider.status.call_count, 2)
        queued = Observation('queued', 128, phase_eta=Estimate.bounds(4, 8, 'provider'),
                             queue=QueuePosition('provider', 2), reason_code='provider_queue')
        poller.receive(RemoteStatus('private-remote-id', queued), 128)
        with self.store.transaction() as db:
            observations.publish(db, task, poller.latest)
        waiting = self.view(task, 129)
        self.assertEqual(waiting['queue'], {'scope': 'provider', 'ahead': 2})
        self.assertEqual(waiting['reason_code'], 'provider_queue')
        self.assertEqual(waiting['eta']['phase']['max_seconds'], 7)
        self.assertEqual(provider.status.call_count, 2)

    def test_slow_preparation_keeps_subscription_and_records_submission_without_socket(self):
        task = self.image()
        feed = ComfyEvents('http://127.0.0.1', self.data, [self.store.database], lambda: 'instance')
        self.assertFalse(feed._active('instance'))
        self.store.begin_submission(task, uuid(), 1, [])
        self.assertTrue(feed._active('instance'))
        with patch('time.time', return_value=114):
            self.assertIsNone(register(self.store.database, task, uuid(), None, {}, client_id=None))
        with self.store.transaction() as db:
            row = db.execute('SELECT submitted_at,client_id FROM task_observations WHERE task_id=?', (task,)).fetchone()
            self.assertEqual(tuple(row), (114, None))

    @unittest.skipUnless(find_spec('websockets'), 'requires the optional Bridge WebSocket client')
    def test_real_loopback_socket_routes_only_the_bound_attempt(self):
        from websockets.sync.server import serve
        from websockets.exceptions import ConnectionClosed

        task, other = self.image(at=time.time()), self.image(at=time.time())
        prompt, wrong = uuid(), uuid()
        release = Event()
        connected = Event()
        sessions = []
        def send(socket):
            sessions.append(socket.request.path)
            connected.set()
            if release.wait(5):
                try:
                    for target, step in ((wrong, 1), (prompt, 4)):
                        socket.send(json.dumps({'type': 'progress', 'data': {
                            'prompt_id': target, 'node': '10', 'value': step, 'max': 40}}))
                    socket.send(b'private preview')
                    socket.wait_closed(timeout=5)
                except ConnectionClosed:
                    pass

        server = serve(send, '127.0.0.1', 0)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            url = 'http://127.0.0.1:' + str(server.socket.getsockname()[1])
            feed = ComfyEvents(url, self.data, [self.store.database], lambda: 'instance')
            with feed.running():
                self.assertEqual(feed.arm(), feed.client_id)
                self.assertTrue(connected.wait(3))
                graph = {'10': {'class_type': 'KSampler', 'inputs': {'prompt': 'private'}}}
                with self.store.transaction() as db:
                    db.execute("UPDATE jobs SET state='submitting' WHERE task_id IN (?,?)", (task, other))
                register(self.store.database, task, prompt, 'instance', graph, client_id=feed.client_id)
                register(self.store.database, other, wrong, 'retired', graph, client_id=feed.client_id)
                release.set()
                deadline = time.monotonic() + 3
                while not (view := self.view(task, time.time()))['progress'] and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertEqual(view['progress']['current'], 4)
                self.assertEqual(view['phase'], 'sampling')
                self.assertIsNone(self.view(other, time.time())['progress'])
                self.assertNotIn('private', json.dumps(view))
                self.assertEqual(sessions, ['/ws?clientId=' + feed.client_id])
            self.assertIsNone(self.view(task, time.time())['progress'])
            recovered = ComfyEvents(url, self.data, [self.store.database], lambda: 'instance')
            self.assertEqual(recovered.client_id, feed.client_id)
            self.store.finish(task, 'failed', 'output_invalid', None, None, 8)
            self.assertEqual(self.view(task, time.time())['phase'], 'failed')
        finally:
            release.set()
            server.shutdown()
            thread.join()
