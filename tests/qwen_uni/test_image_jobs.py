"""Exercise durable image jobs with the real workflow compiler and fake ComfyUI."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from comfy_workflow_api import APIError, WorkflowAPI
from comfy_workflow_api.workflows.qwen_uni.contract import CHATR, QWEN
from comfy_workflow_api.backend import ExternalGpuBusy
from comfy_workflow_api.workflows.image_jobs.service import ImageJobError, ImageJobs
from comfy_workflow_api.operations.environment_monitor import EnvironmentView
from comfy_workflow_api.storage import read_json, write_json
from comfy_workflow_api.task_status import Observation, Progress, store as observations

from support.fixtures import FakeComfyUI, PALETTE, ROBOT, ROOT, grayscale_png


class WorkerExit(BaseException):
    pass


class ImageJobsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        for name in ('config', 'workflows'):
            shutil.copytree(ROOT / name, root / name)
        path = root / 'config/settings.toml'
        path.write_text(path.read_text().replace('enabled = true', 'enabled = false'))
        self.client = FakeComfyUI()
        self.api = WorkflowAPI(root, client=self.client)
        self.api.settings['poll_interval'] = 0
        self.api.settings['retention']['max_tasks'] = 1
        for kind in ('input', 'output'):
            self.api.settings['retention'][f'comfy_{kind}_dir'] = str(root/'ComfyUI'/kind/'comfy-workflow-api')
        self.ready = True
        self.jobs = self.reopen()

    def reopen(self):
        return ImageJobs(self.api, lambda: self.ready)

    def submit(self, **kwargs):
        task_id = str(uuid.uuid4())
        self.jobs.submit(task_id, 'A geometric robot', **kwargs)
        return task_id

    def test_auto_start_admission_persists_while_backend_is_unready(self):
        self.ready = False
        self.jobs = ImageJobs(self.api, lambda: self.ready, wait_for_environment=True)
        task_id = self.submit()
        self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['state'], 'pending')
        self.assertEqual(self.client.posts, [])
        self.ready = True
        self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['state'], 'queued')
        self.assertEqual(len(self.client.posts), 1)

    def test_sampler_event_before_post_response_uses_the_public_task_and_survives_ack(self):
        instance, client_id = 'fixture-instance', str(uuid.uuid4())
        write_json(self.api.data/'comfyui-service/state.json', {'service_instance_id': instance})
        self.jobs.progress_feed = Mock()
        self.jobs.progress_feed.arm.return_value = client_id
        task = self.submit(model=QWEN, preset='quality')
        actual = self.client.request
        def request(path, method='GET', body=None, **kwargs):
            if path == '/prompt':
                self.assertEqual(body['client_id'], client_id)
                with self.jobs.store.transaction() as db:
                    record = db.execute('SELECT * FROM task_observations WHERE task_id=?', (task,)).fetchone()
                    self.assertEqual((record['prompt_id'], record['instance']), (body['prompt_id'], instance))
                    self.assertEqual(json.loads(record['nodes'])['458'], 'sampling')
                    observed = Observation('sampling', record['submitted_at'], Progress('step', 1, 40))
                    self.assertTrue(observations.publish(db, task, observed, executing=True,
                                                        binding=(body['prompt_id'], instance, client_id)))
            return actual(path, method, body, **kwargs)
        with patch.object(self.client, 'request', side_effect=request):
            self.jobs.tick()
        result = self.jobs.status(task)
        self.assertEqual((result['state'], result['status_detail']['phase']), ('running', 'sampling'))
        self.client.complete()
        self.jobs.tick()
        done = self.jobs.status(task)
        self.assertEqual(done['status_detail']['next_action'], 'fetch_result')
        self.assertIsNone(done['status_detail']['progress'])

    def test_idle_wait_timeout_ends_an_image_that_never_dispatched(self):
        self.ready = False
        self.jobs = ImageJobs(self.api, lambda: self.ready, wait_for_environment=True)
        task_id = self.submit()
        with self.jobs.store.transaction() as db:
            db.execute('UPDATE jobs SET created=0 WHERE task_id=?', (task_id,))
        self.jobs.tick()
        status = self.jobs.status(task_id)
        self.assertEqual(status['status_detail']['reason_code'], 'backend_unavailable')
        self.assertEqual((status['task_id'], status['state'], status['error_code']),
                         (task_id, 'failed', 'backend_unavailable'))
        self.assertEqual(self.client.posts, [])

    def test_external_activity_after_preparation_fails_without_a_prompt_attempt(self):
        environment = Mock()
        environment.require_dispatch.side_effect = [None, ExternalGpuBusy()]
        self.jobs = ImageJobs(self.api, lambda: self.ready, environment=environment)
        task_id = self.submit()
        self.jobs.tick()
        status = self.jobs.status(task_id)
        self.assertEqual((status['task_id'], status['state'], status['error_code']), (task_id, 'failed', ExternalGpuBusy.code))
        self.assertIsNone(self.jobs.store.prompt_id(task_id))
        self.assertEqual(self.client.posts, [])

    def test_cooling_defers_a_new_image_and_confirmed_interruption_reaches_the_queue(self):
        service = self.api.data / 'comfyui-service'
        write_json(service / 'state.json', {'service_instance_id': 'instance'})
        thermal = service / 'thermal/state.json'
        write_json(thermal, {'cooling': True})
        self.jobs = ImageJobs(self.api, lambda: self.ready, environment=EnvironmentView(self.api.data))
        task_id = self.submit()
        self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['state'], 'pending')
        self.assertEqual(self.client.posts, [])
        write_json(thermal, {'cooling': False})
        self.jobs.tick()
        scope, = (self.api.data / 'runs').glob('*')
        prompt = read_json(scope / 'task.json')['prompt_id']
        write_json(scope / 'thermal-stop.json', {'state': 'attempted', 'prompt_id': prompt,
                                                  'service_instance_id': 'instance'})
        self.client.histories[prompt] = {'status': {'messages': [['execution_interrupted', {}]]}}
        self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['error_code'], 'thermal_stop')
        self.assertEqual(len(self.client.posts), 1)

    def test_completion_wins_if_thermal_stop_races_with_result(self):
        write_json(self.api.data / 'comfyui-service/state.json', {'service_instance_id': 'instance'})
        task_id = self.submit()
        self.jobs.tick()
        scope, = (self.api.data / 'runs').glob('*')
        prompt = read_json(scope / 'task.json')['prompt_id']
        write_json(scope / 'thermal-stop.json', {'state': 'attempted', 'prompt_id': prompt,
                                                  'service_instance_id': 'instance'})
        self.client.complete()
        self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['state'], 'completed')
        self.assertEqual(self.jobs.result(task_id)[1], ROBOT)

    def test_optional_sleep_guard_allows_submission_and_png_without_a_desktop(self):
        self.api.settings['sleep_guard']['enabled'] = True
        for policy, images in [('disabled', ()), ('unknown', (ROBOT,))]:
            with self.subTest(policy=policy), patch('comfy_workflow_api.operations.power.guard.policy_for', return_value=policy), \
                    patch('comfy_workflow_api.operations.power.guard.start') as start:
                task = self.submit(images=images)
                self.jobs.tick()
                self.client.complete()
                self.jobs.tick()
                self.assertEqual(self.jobs.result(task)[1], ROBOT)
                start.assert_not_called()
                self.assertFalse((self.api.data/'sleep-guard').exists())
        self.assertEqual(len(self.client.posts), 2)

    def test_confirmed_sleep_policy_requires_a_lock_before_any_gpu_request(self):
        self.api.settings['sleep_guard']['enabled'] = True
        task = str(uuid.uuid4())
        with patch('comfy_workflow_api.operations.power.guard.policy_for', return_value='gnome'), \
                patch('comfy_workflow_api.operations.power.guard.start', side_effect=PermissionError):
            with self.assertRaises(ImageJobError) as refused:
                self.jobs.submit(task, 'Shapes', images=(ROBOT,))
        self.assertEqual(refused.exception.code, 'backend_unavailable')
        self.assertIsNone(self.jobs.store.find(task))
        self.assertFalse(self.client.uploads or self.client.posts)
        self.assertFalse(list((self.api.data/'sleep-guard/leases').glob('*.json')))

    def test_desktop_disappearing_during_lock_acquisition_allows_one_prompt(self):
        self.api.settings['sleep_guard']['enabled'] = True
        with patch('comfy_workflow_api.operations.power.guard.policy_for', side_effect=['gnome', 'unknown', 'unknown', 'unknown']), \
                patch('comfy_workflow_api.operations.power.guard.start', side_effect=RuntimeError) as start:
            task = self.submit()
            self.jobs.tick()
            self.client.complete()
            self.jobs.tick()
            self.assertEqual(self.jobs.result(task)[1], ROBOT)
        start.assert_called_once()
        self.assertEqual(len(self.client.posts), 1)
        self.assertFalse(list((self.api.data/'sleep-guard/tickets').glob('*.json')))

    def test_concurrent_duplicates_are_one_durable_job(self):
        request_id = str(uuid.uuid4())
        with ThreadPoolExecutor(max_workers=4) as threads:
            results = list(threads.map(lambda _: self.jobs.submit(request_id, 'A colored cube'), range(4)))
        self.assertEqual({item['task_id'] for item in results}, {request_id})
        self.jobs = self.reopen()
        self.assertTrue(self.jobs.tick())
        self.assertEqual(len(self.client.posts), 1)
        self.assertEqual(self.jobs.status(request_id)['state'], 'queued')
        self.assertEqual(self.jobs.submit(request_id, 'A colored cube')['state'], 'queued')
        with self.assertRaises(ImageJobError) as conflict:
            self.jobs.submit(request_id, 'A different cube')
        self.assertEqual(conflict.exception.code, 'request_conflict')

    def test_dispatch_uses_accepted_model_across_default_switches(self):
        for model, replacement, steps in [(QWEN, CHATR, 40), (CHATR, QWEN, 8)]:
            self.api.settings['qwen_image']['default_model'] = model
            job = self.submit()
            self.api.settings['qwen_image']['default_model'] = replacement
            self.assertEqual(self.jobs.submit(job, 'A geometric robot', model=model)['task_id'], job)
            with self.assertRaises(ImageJobError) as conflict:
                self.jobs.submit(job, 'A geometric robot')
            self.assertEqual(conflict.exception.code, 'request_conflict')
            self.jobs.tick()
            self.assertEqual(self.client.posts[-1]['prompt']['458']['inputs']['steps'], steps)
            self.client.complete()
            self.jobs.tick()

    def test_each_model_and_preset_is_distinct_for_replay_and_status(self):
        for model, other in ((QWEN, CHATR), (CHATR, QWEN)):
            for preset in ('fast', 'quality'):
                job = self.submit(model=model, preset=preset)
                context = self.jobs.status(job)['status_detail']['context']
                self.assertEqual((context['model'], context['preset']), (model, preset))
                self.assertEqual(self.jobs.submit(job, 'A geometric robot', model=model, preset=preset)['task_id'], job)
                with self.assertRaises(ImageJobError) as conflict:
                    self.jobs.submit(job, 'A geometric robot', model=other, preset=preset)
                self.assertEqual(conflict.exception.code, 'request_conflict')

    def test_omission_always_resolves_to_model_default(self):
        quality = self.submit(preset='quality')
        with self.assertRaises(ImageJobError) as conflict:
            self.jobs.submit(quality, 'A geometric robot')
        self.assertEqual(conflict.exception.code, 'request_conflict')
        job = self.submit(preset='fast')
        self.assertEqual(self.jobs.submit(job, 'A geometric robot')['task_id'], job)
        with self.assertRaises(ImageJobError):
            self.jobs.submit(job, 'A geometric robot', preset='quality')

        self.api.settings['qwen_image']['default_model'] = QWEN
        previous = self.submit()
        self.api.settings['qwen_image']['uni_default_preset'] = 'fast'
        self.assertEqual(self.jobs.submit(previous, 'A geometric robot', preset='quality')['task_id'], previous)
        with self.assertRaises(ImageJobError) as conflict:
            self.jobs.submit(previous, 'A geometric robot')
        self.assertEqual(conflict.exception.code, 'request_conflict')
        current = self.submit()
        self.assertEqual(self.jobs.status(current)['status_detail']['context']['preset'], 'fast')

    def test_admission_checks_backend_again_before_post(self):
        self.ready = False
        with self.assertRaises(ImageJobError) as unavailable:
            self.submit()
        self.assertEqual(unavailable.exception.code, 'backend_unavailable')
        self.ready = True
        task_id = self.submit()
        self.ready = False
        self.jobs.tick()
        status = self.jobs.status(task_id)
        self.assertEqual((status['task_id'], status['state'], status['error_code']),
                         (task_id, 'failed', 'backend_unavailable'))
        self.assertFalse(self.client.posts)

    def test_managed_worker_rechecks_the_instance_under_admission(self):
        write_json(self.api.data/'comfyui-service/state.json', {'service_instance_id': 'a'})
        self.jobs = ImageJobs(self.api)
        with patch('comfy_workflow_api.operations.comfyui.readiness.ready_instance', side_effect=['a', 'b']) as ready:
            job = self.submit()
            self.jobs.tick()
        self.assertEqual(ready.call_count, 2)
        self.assertEqual(self.jobs.status(job)['error_code'], 'backend_unavailable')
        self.assertFalse(self.client.posts)

    def test_unknown_ack_reconciles_without_second_post_and_returns_verified_png(self):
        task_id = self.submit()
        self.client.lost_ack = True
        self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['state'], 'submission_uncertain')
        self.client.complete()
        self.jobs = self.reopen()
        self.jobs.tick()
        metadata, png = self.jobs.result(task_id)
        self.assertEqual(metadata['seed_used'], '0')
        self.assertEqual(png, ROBOT)
        self.assertEqual(self.jobs.result(task_id), (metadata, png))
        self.assertEqual(len(self.client.posts), 1)
        self.assertEqual(self.client.downloads, 1)

    def test_backend_status_outage_releases_queue_slot_after_reconciliation_window(self):
        self.api.settings['image_jobs']['max_pending_tasks'] = 1
        self.api.settings['wait_timeout'] = 10
        self.jobs = self.reopen()
        with patch('comfy_workflow_api.workflows.image_jobs.service.time.time', return_value=100) as clock:
            task_id = self.submit()
            self.jobs.tick()
            self.assertEqual(self.jobs.status(task_id)['state'], 'queued')
            with patch.object(self.client, 'request', side_effect=TimeoutError):
                self.jobs.tick()
                status = self.jobs.status(task_id)
                self.assertEqual((status['task_id'], status['state'], status['error_code']),
                                 (task_id, 'submission_uncertain', 'backend_status_unavailable'))
                self.assertEqual(status['status_detail']['next_action'], 'poll')
                with self.assertRaises(ImageJobError) as full:
                    self.submit()
                self.assertEqual(full.exception.code, 'queue_full')
                self.jobs = self.reopen()
                clock.return_value = 110
                self.jobs.tick()
                self.assertFalse(self.jobs.tick())
            self.assertEqual(len(self.client.posts), 1)
            self.assertEqual(self.jobs.submit(task_id, 'A geometric robot')['state'], 'submission_uncertain')
            self.assertEqual(self.jobs.status(self.submit())['state'], 'pending')

    def test_worker_restart_retries_only_preparation_before_dispatch(self):
        task_id = self.submit(images=(ROBOT,))
        with patch.object(self.client, 'upload', side_effect=WorkerExit):
            with self.assertRaises(WorkerExit):
                self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['state'], 'submitting')
        self.assertFalse(self.client.posts)
        self.jobs = self.reopen()
        self.jobs.tick()
        self.jobs.tick()
        self.assertEqual(self.jobs.status(task_id)['state'], 'queued')
        self.assertEqual(len(self.client.posts), 1)
        self.assertEqual(self.client.uploads, [ROBOT])

    def test_pending_chatr_job_pins_backend_without_changing_public_identity(self):
        request = self.client.request
        def with_pose_loader(path, *args, **kwargs):
            if path == '/object_info/LoraLoaderModelOnly':
                return {'LoraLoaderModelOnly': {'input': {'required': {
                    'lora_name': [['VNCCS_QI2_PoseStudioV3.safetensors']],
                }}}}
            return request(path, *args, **kwargs)
        self.enterContext(patch.object(self.client, 'request', side_effect=with_pose_loader))
        for before, after, sampler in [('90k', 'v0.2', 'euler'), ('v0.2', '90k', 'er_sde')]:
            self.api.settings['qwen_image']['chatr_backend'] = before
            args = {'images': (ROBOT, PALETTE), 'preset': 'quality'}
            task = self.submit(**args, pose_control=True)
            self.api.settings['qwen_image']['chatr_backend'] = after
            self.jobs = self.reopen()
            replay = self.jobs.submit(task, 'A geometric robot', **args, pose_control=True)
            self.assertEqual(replay['task_id'], task)
            self.assertEqual(replay['pose_control_supported'], before == 'v0.2')
            self.assertNotIn('pose_control_applied', replay)
            context = self.jobs.status(task)['status_detail']['context']
            self.assertEqual(context['model'], CHATR)
            self.assertNotIn('chatr_backend', context)
            self.jobs.tick()
            graph = self.client.posts[-1]['prompt']
            self.assertEqual(graph['458']['inputs']['sampler_name'], sampler)
            self.assertEqual('pose_lora' in graph, before == 'v0.2')
            if before == '90k':
                self.assertEqual(graph['474']['inputs']['images.image_1'], ['input_1', 0])
                self.assertEqual(graph['474']['inputs']['images.image_2'], ['input_2', 0])
                self.assertFalse(graph['468']['inputs']['switch'])
            self.client.complete()
            self.jobs.tick()
            self.jobs = self.reopen()
            result = self.jobs.result(task)[0]
            self.assertEqual(result['model'], CHATR)
            replay = self.jobs.submit(task, 'A geometric robot', **args, pose_control=True)
            self.assertEqual(replay['state'], 'completed')
            for receipt in (result, replay, self.jobs.status(task)):
                self.assertEqual(receipt['pose_control_applied'], 'pose_lora' in graph)
                if before == '90k':
                    self.assertEqual(receipt['pose_control_reason'], 'requires_chatr_v02')
            if before == '90k':
                self.assertEqual(self.jobs.submit(task, 'A geometric robot', **args)['task_id'], task)
            else:
                with self.assertRaises(ImageJobError) as conflict:
                    self.jobs.submit(task, 'A geometric robot', **args)
                self.assertEqual(conflict.exception.code, 'request_conflict')

    def test_pose_bypass_is_reported_without_changing_the_edit(self):
        self.api.settings['qwen_image']['chatr_backend'] = 'v0.2'
        images = (ROBOT, PALETTE, ROBOT)
        task = self.submit(images=images, pose_control=True)
        self.assertFalse(self.jobs.status(task)['pose_control_supported'])
        self.jobs.tick()
        self.assertEqual(self.client.uploads, list(images))
        self.assertNotIn('pose_lora', self.client.posts[-1]['prompt'])
        self.client.complete()
        self.jobs.tick()
        for receipt in (self.jobs.status(task), self.jobs.result(task)[0]):
            self.assertFalse(receipt['pose_control_applied'])
            self.assertEqual(receipt['pose_control_reason'], 'requires_exactly_two_references')
        with self.jobs.store.transaction() as db:
            db.execute("UPDATE jobs SET result='{' WHERE task_id=?", (task,))
        self.assertNotIn('pose_control_applied', self.jobs.status(task))
        self.assertEqual(self.jobs.submit(task, 'A geometric robot', images=images, pose_control=True)['state'], 'completed')
        with self.assertRaises(ImageJobError) as invalid:
            self.jobs.result(task)
        self.assertEqual(invalid.exception.code, 'output_invalid')

    def test_supported_pose_without_the_weight_fails_before_upload(self):
        self.api.settings['qwen_image']['chatr_backend'] = 'v0.2'
        task = self.submit(images=(ROBOT, PALETTE), pose_control=True)
        with patch.object(self.client, 'request', return_value={}):
            self.jobs.dispatch_next()
        self.assertEqual(self.jobs.status(task)['error_code'], 'pose_control_unavailable')
        self.assertNotIn('pose_control_applied', self.jobs.status(task))
        self.assertEqual(self.client.uploads, [])
        self.assertEqual(self.client.posts, [])

    def test_transient_pose_loader_errors_retry_the_same_task_before_upload(self):
        self.api.settings['qwen_image']['chatr_backend'] = 'v0.2'
        args = {'images': (ROBOT, PALETTE), 'pose_control': True}
        original = self.client.request
        for failure in (APIError(503, 'temporarily unavailable'), TimeoutError('timed out')):
            with self.subTest(failure=failure):
                loader = Mock(side_effect=[failure, {'LoraLoaderModelOnly': {'input': {'required': {
                    'lora_name': [['VNCCS_QI2_PoseStudioV3.safetensors']],
                }}}}])

                def request(path, *args, **kwargs):
                    if path == '/object_info/LoraLoaderModelOnly':
                        return loader()
                    return original(path, *args, **kwargs)

                task = self.submit(**args)
                self.jobs.poll_interval = 5
                uploads, posts = len(self.client.uploads), len(self.client.posts)
                with patch.object(self.client, 'request', side_effect=request):
                    self.assertTrue(self.jobs.dispatch_next())
                    status = self.jobs.status(task)
                    self.assertEqual(status['state'], 'pending')
                    self.assertEqual(status['status_detail']['reason_code'], 'backend_unavailable')
                    self.assertEqual((len(self.client.uploads), len(self.client.posts)), (uploads, posts))
                    self.assertFalse(self.jobs.dispatch_next())
                    self.assertEqual(loader.call_count, 1)

                    self.jobs = self.reopen()
                    self.assertEqual(self.jobs.submit(task, 'A geometric robot', **args),
                                     {'task_id': task, 'state': 'pending', 'pose_control_supported': True})
                    self.assertFalse(self.jobs.dispatch_next())
                    with self.jobs.store.transaction() as db:
                        db.execute('UPDATE jobs SET next_check=0 WHERE task_id=?', (task,))
                    self.assertTrue(self.jobs.dispatch_next())
                    self.assertEqual(self.jobs.status(task)['state'], 'queued')
                    self.assertEqual(self.client.uploads[uploads:], [ROBOT, PALETTE])
                    self.assertEqual(len(self.client.posts), posts + 1)
                    self.assertIn('pose_lora', self.client.posts[-1]['prompt'])
                self.client.complete()
                self.jobs.tick()
                self.assertEqual(self.jobs.status(task)['state'], 'completed')

    def test_pose_loader_timeout_after_retry_window_fails_as_backend_unavailable(self):
        self.api.settings['qwen_image']['chatr_backend'] = 'v0.2'
        task = self.submit(images=(ROBOT, PALETTE), pose_control=True)
        with self.jobs.store.transaction() as db:
            db.execute('UPDATE jobs SET created=0 WHERE task_id=?', (task,))
        with patch.object(self.client, 'request', side_effect=APIError(503, 'temporarily unavailable')):
            self.jobs.dispatch_next()
        status = self.jobs.status(task)
        self.assertEqual((status['state'], status['error_code']), ('failed', 'backend_unavailable'))
        self.assertEqual(self.client.uploads, [])
        self.assertEqual(self.client.posts, [])

    def test_edit_keeps_order_and_auto_latent_and_replaces_reference_seed(self):
        self.api.settings['qwen_image']['chatr_backend'] = 'v0.2'
        t2i = self.submit(seed=str(2**64 - 1))
        self.jobs.tick()
        self.client.complete()
        self.jobs.tick()
        self.assertEqual(self.jobs.result(t2i)[0]['seed_used'], str(2**64 - 1))
        self.submit(images=(PALETTE, ROBOT), seed=str(2**64 - 1))
        with patch('comfy_workflow_api.workflows.qwen_uni.seed_policy.secrets.randbits', return_value=123):
            self.jobs.tick()
        self.assertEqual(self.client.uploads, [PALETTE, ROBOT])
        graph = self.client.posts[-1]['prompt']
        encoder = graph['474']['inputs']
        self.assertEqual(encoder['images.image_1'], ['rgba_1', 0])
        self.assertEqual(encoder['images.image_2'], ['rgba_2', 0])
        self.assertEqual(encoder['resolution'], 1024)
        self.assertEqual(graph['size']['inputs']['image'], ['input_1', 0])
        self.assertEqual(graph['458']['inputs']['latent_image'], ['latent', 0])
        self.assertEqual(graph['458']['inputs']['steps'], 8)
        self.assertNotIn('pruna_sigmas', graph)
        self.assertEqual(graph['458']['inputs']['seed'], 123)

    def test_saved_output_survives_cleanup_after_worker_crashes_before_archive(self):
        task_id = self.submit()
        self.jobs.tick()
        self.client.complete()
        with patch.object(self.jobs, '_finish', side_effect=WorkerExit):
            with self.assertRaises(WorkerExit):
                self.jobs.tick()
        with self.jobs.store.transaction() as db:
            backend_id = db.execute('SELECT backend_id FROM jobs WHERE task_id=?', (task_id,)).fetchone()[0]
        backend = self.api.data / 'runs' / backend_id
        self.assertTrue((backend / '.result-pinned').is_file())
        # Force SDK retention to run with another eligible task present.
        other_id = str(uuid.uuid4())
        other = self.api.data / 'runs' / other_id
        write_json(other / 'task.json', {'task_id': other_id, 'base_url': self.client.base_url,
                                        'state': 'failed', 'created_at': '2020-01-01'})
        write_json(other / 'history.json', {})
        write_json(other / 'result.json', {})
        for kind in ('input', 'output'):
            folder = self.api.root / 'fake' / kind / 'comfy-workflow-api'
            folder.mkdir(parents=True)
            self.api.settings['retention'][f'comfy_{kind}_dir'] = str(folder)
        self.assertNotIn(backend_id, self.api.cleanup(dry_run=True)['task_ids'])
        self.jobs = self.reopen()
        self.jobs.tick()
        self.assertEqual(self.jobs.result(task_id)[1], ROBOT)
        self.assertEqual(self.client.downloads, 1)
        self.assertFalse((backend / '.result-pinned').exists())

    def test_expired_png_releases_payload_and_preserves_replay_and_seed(self):
        first = self.submit(seed='21')
        self.jobs.tick()
        self.client.complete()
        self.jobs.tick()
        second = self.submit(seed='22')
        self.jobs.tick()
        self.client.complete()
        self.jobs.tick()
        metadata, _ = self.jobs.result(second)
        with self.jobs.store.transaction() as db:
            self.assertEqual(db.execute('PRAGMA auto_vacuum').fetchone()[0], 2)
            old = db.execute('SELECT state, png, request, result FROM jobs WHERE task_id=?', (first,)).fetchone()
            self.assertEqual(tuple(old), ('expired', None, None, None))
            seeds = {row[0] for row in db.execute('SELECT seed FROM image_seeds WHERE sha256=?', (metadata['sha256'],))}
            self.assertEqual(seeds, {'21', '22'})
        self.assertEqual(self.reopen().submit(first, 'A geometric robot', seed='21')['state'], 'expired')
        with self.assertRaises(ImageJobError) as expired:
            self.jobs.result(first)
        self.assertEqual(expired.exception.code, 'result_expired')
        self.assertEqual(len(self.client.posts), 2)

    def test_incomplete_or_corrupt_png_is_not_archived(self):
        original = self.client.request
        corrupt = bytearray(ROBOT)
        corrupt[corrupt.index(b'IDAT') + 4] ^= 1
        for damaged in (ROBOT[:24], ROBOT[:-12], bytes(corrupt), grayscale_png(64, 64, pixels=b'\0')):
            with self.subTest(length=len(damaged)):
                task_id = self.submit()
                self.jobs.tick()
                self.client.complete()

                def reply(path, *args, **kwargs):
                    if path.startswith('/view?'):
                        return damaged
                    return original(path, *args, **kwargs)

                with patch.object(self.client, 'request', side_effect=reply):
                    self.jobs.tick()
                self.assertEqual(self.jobs.status(task_id).get('error_code'), 'output_invalid')
                self.assertIsNone(self.jobs.store.result(task_id)['png'])
        self.assertEqual(len(self.client.posts), 4)

    def test_recovery_rejects_truncated_png_even_with_matching_saved_hash(self):
        task_id = self.submit()
        self.jobs.tick()
        self.client.complete()
        with self.jobs.store.transaction() as db:
            backend_id = self.jobs.store.progress(db, task_id)['backend_id']
        receipt = self.api.fetch(backend_id)
        output = receipt['outputs'][0]
        truncated = grayscale_png(output['width'], output['height'], pixels=b'\0')
        Path(output['path']).write_bytes(truncated)
        output['sha256'] = hashlib.sha256(truncated).hexdigest()
        write_json(self.api.data / 'runs' / backend_id / 'result.json', receipt)

        self.reopen().tick()
        self.assertEqual(self.jobs.status(task_id)['error_code'], 'output_invalid')
        self.assertIsNone(self.jobs.store.result(task_id)['png'])
        self.assertEqual(len(self.client.posts), 1)

    def test_damaged_archive_is_rechecked_without_replacing_bytes_or_request_identity(self):
        task_id = self.submit()
        damaged = grayscale_png(64, 64, pixels=b'\0')
        metadata = {'task_id': task_id, 'width': 64, 'height': 64, 'seed_used': '0',
                    'sha256': hashlib.sha256(damaged).hexdigest()}
        self.jobs.store.finish(task_id, 'completed', None, metadata, damaged, 4)
        with self.assertRaises(ImageJobError) as invalid:
            self.jobs.result(task_id)
        self.assertEqual(invalid.exception.code, 'output_invalid')
        replay = self.jobs.submit(task_id, 'A geometric robot')
        self.assertEqual((replay['state'], replay['error_code']), ('failed', 'output_invalid'))
        self.assertEqual(self.jobs.store.result(task_id)['png'], damaged)
        self.assertEqual(self.client.posts, [])

    def test_missing_output_fails_without_repeating_the_post(self):
        for with_output, error in ((False, None), (True, APIError(404, 'gone')), (True, TimeoutError())):
            with self.subTest(error=error):
                self.jobs.reconcile_seconds = 0
                task_id = self.submit()
                self.jobs.tick()
                self.client.complete(with_output)
                self.client.download_error = error
                self.jobs.tick()
                self.assertEqual(self.jobs.status(task_id)['error_code'], 'output_unavailable')
                self.assertFalse(self.jobs.tick())
        self.assertEqual(len(self.client.posts), 3)
        self.assertEqual(len(self.api.cleanup()['task_ids']), 2)


if __name__ == '__main__':
    unittest.main()
