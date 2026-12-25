"""Offline lifecycle and clip verification for the Windows Omni adapter."""
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from comfy_workflow_api.backend import WorkflowRejected
from comfy_workflow_api.gateway.native.jobs import JobError, Jobs
from comfy_workflow_api.storage import read_json, try_file_lock, write_json
from comfy_workflow_api.workflows.h3_omni import runner as omni
from comfy_workflow_api.workflows.h3_omni.multiref import OmniMultirefRunner
from comfy_workflow_api.workflows.h3_omni.retake import RetakeRunner
from comfy_workflow_api.workflows.video.mp4 import verify_mp4


class WindowsOmniTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.api = Mock()
        self.api.data = Path(home)
        self.api.settings = {'omni': {'multiref_enabled': True, 'av_references_enabled': True,
                                     'retake_profiles': [{'resolution': '768x448', 'min_frames': 96, 'max_frames': 124}]},
                             'wait_timeout': 4}
        self.api.runtime.submitting.side_effect = lambda *args: nullcontext('synthetic-instance')
        from comfy_workflow_api.platforms import windows_host
        for module in ('video.runner', 'h3_omni.multiref', 'h3_omni.retake'):
            self.enterContext(patch('comfy_workflow_api.workflows.' + module + '.host', windows_host))

    def test_windows_disable_av_references_and_retake_even_if_configured(self):
        mixed = OmniMultirefRunner(self.api)
        self.assertTrue(mixed.enabled)
        self.assertIsNone(mixed.environment)
        self.assertIsNone(mixed.pci)
        mixed.check_admission({})
        with self.assertRaisesRegex(WorkflowRejected, 'audio and video references are disabled'):
            mixed.check_admission({'has_video_reference': True})
        with self.assertRaisesRegex(WorkflowRejected, 'no enabled hardware-tested profiles'):
            RetakeRunner(self.api).check_admission({'target_frames': 124})

    def test_guarded_worker_lost_ack_recovers_from_history_without_resubmission(self):
        runner = omni.OmniRunner(self.api)
        runner.progress_feed = Mock()
        runner.progress_feed.arm.return_value = str(uuid4())
        task = str(uuid4())
        source = b'synthetic fixture'
        jobs = Jobs(self.api.data, [runner], 3)
        gpu_lock = jobs.slot
        scope = runner.scope(task)
        payload = {'prompt': 'Blue cube <Picture 1>'}
        with jobs.store.transaction(immediate=True) as db:
            jobs.store.insert(db, task, 'owner', 'replay', 'synthetic-fingerprint', runner.workflow, runner.version,
                              payload, 5, {'first_png': source, 'last_png': source}, runner.status_context(payload))
        history_entered, allow_history = Event(), Event()
        self.addCleanup(allow_history.set)
        posts = []
        history = {task: {'status': {'status_str': 'success', 'completed': True}, 'outputs': {'92': {'videos': [{
            'type': 'output', 'subfolder': f'{omni.output_namespace}/{task}'.replace('/', chr(92)),
            'filename': 'clip_001.mp4',
        }]}}}}

        def request(path, method='GET', body=None, **options):
            if path == '/prompt':
                with try_file_lock(gpu_lock) as contender:
                    posts.append((contender is None, method, body))
                raise TimeoutError('simulated lost ComfyUI acknowledgment')
            if path.startswith('/view?'):
                return source
            if path.startswith('/history/'):
                history_entered.set()
                if not allow_history.wait(5):
                    raise TimeoutError('test did not release history')
                return history
            raise AssertionError(path)

        runner.client.upload.side_effect = lambda uploaded, task, digest, namespace: (
            f'{namespace}\\{task}/{digest}.png')
        runner.client.request.side_effect = request
        with patch.object(omni, 'check_live'), patch('subprocess.Popen') as child:
            with try_file_lock(gpu_lock) as slot:
                jobs.dispatch(task, slot)
            child.assert_not_called()

        self.assertTrue(history_entered.wait(3))
        self.assertEqual(read_json(scope / 'receipt.json')['state'], 'unknown')
        self.assertEqual(runner.status(task)['state'], 'unknown')  # receipt lock excludes recovery
        with try_file_lock(gpu_lock) as contender:
            self.assertIsNotNone(contender)
        self.assertEqual(len(posts), 1)
        held, method, body = posts[0]
        self.assertTrue(held)
        self.assertEqual((method, body['prompt_id'], body['client_id']),
                         ('POST', task, runner.progress_feed.arm.return_value))
        allow_history.set()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            with try_file_lock(scope / 'worker.lock') as owner:
                if owner is not None:
                    break
            time.sleep(0.02)
        else:
            self.fail('receipt lock was not released')
        fresh_runner = omni.OmniRunner(self.api)
        fresh_jobs = Jobs(self.api.data, [fresh_runner], 3)
        self.assertEqual(fresh_runner.status(task)['state'], 'collecting')
        with self.assertRaisesRegex(JobError, 'not found'):
            fresh_jobs.status('another-owner', task)
        self.assertEqual(len(posts), 1)
        self.assertFalse((scope / 'resources.json').exists())

    def test_process_exit_during_dispatch_only_reconciles_bound_prompt(self):
        runner = omni.OmniRunner(self.api)
        task = str(uuid4())
        write_json(runner.scope(task) / 'receipt.json', {'state': 'dispatching', 'prompt_id': task})
        self.api.client.request.side_effect = [{}, {'queue_running': [[0, task]]}]
        self.assertEqual(runner.status(task)['state'], 'running')
        self.assertEqual([call.args[0] for call in self.api.client.request.call_args_list], ['/history/' + task, '/queue'])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires offline ffmpeg and ffprobe')
    def test_download_is_decoded_by_configured_probe_and_only_verified_clip_published(self):
        runner = omni.OmniRunner(self.api)
        self.api.settings['omni']['ffprobe_path'] = shutil.which('ffprobe')
        task = str(uuid4())
        scope = runner.scope(task)
        scope.mkdir()
        video = scope / 'synthetic.mp4'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi',
                        '-i', 'color=c=red:s=64x64:r=24', '-frames:v', '124', '-c:v', 'mpeg4', str(video)],
                       check=True, timeout=10)
        content = video.read_bytes()
        video.unlink()
        runner.client.request.return_value = content
        receipt = {'filename': 'clip_001.mp4', 'width': 64, 'height': 64, 'require_audio': False}
        with self.assertRaisesRegex(ValueError, 'decodable'):
            runner.result(task, receipt | {'width': 128})
        self.assertFalse(runner.result_path(task).exists())
        self.assertEqual(list(scope.iterdir()), [])
        self.assertEqual(runner.result(task, receipt), {'sha256': sha256(content).hexdigest(), 'bytes': len(content)})

    def test_missing_probe_has_no_implicit_python_fallback(self):
        with patch.object(subprocess, 'check_output', side_effect=FileNotFoundError):
            with self.assertRaisesRegex(RuntimeError, 'omni.ffprobe_path'):
                verify_mp4(Path('synthetic.mp4'), None, ffprobe='not-a-probe')
