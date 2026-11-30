import asyncio
import base64
from contextlib import nullcontext
from hashlib import sha256
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from comfy_workflow_api.client import APIError
from comfy_workflow_api.gateway.dispatch import dispatch_tick
from comfy_workflow_api.gateway.native.jobs import JobError, Jobs
from comfy_workflow_api.settings import load_settings
from comfy_workflow_api.storage import read_json, write_json
from comfy_workflow_api.workflows.h3_omni import compiler, video


dimensions = {
    'min_width': 768, 'max_width': 832, 'width_step': 32,
    'min_height': 448, 'max_height': 480, 'height_step': 32,
}


class OmniSettingsTests(unittest.TestCase):
    def load(self, text):
        with TemporaryDirectory() as directory:
            config = Path(directory) / 'settings.toml'
            config.write_text(text)
            with patch.dict('os.environ', {'COMFY_BRIDGE_CONFIG': str(config)}):
                return load_settings(Path(directory))['omni']

    def test_output_dimensions_and_multiref_configuration(self):
        self.assertEqual(self.load(''), {'enabled': False, 'multiref_enabled': False})
        grid = '\n'.join(f'{key} = {value}' for key, value in dimensions.items())
        self.assertEqual(self.load('[omni.output_dimensions]\n' + grid)['output_dimensions'], dimensions)
        for config in (
            '[omni]\nmultiref_enabled = 1',
            '[omni.output_dimensions]\n' + grid.replace('width_step = 32', 'width_step = 0'),
            '[omni.output_dimensions]\n' + grid.replace('min_width = 768', 'min_width = 767'),
            '[omni.output_dimensions]\nmin_width = 768',
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                self.load(config)


@unittest.skipUnless(find_spec('mcp') is not None, 'requires the optional mcp extra')
class OmniDimensionsTests(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        from comfy_workflow_api.workflows.h3_omni import multiref, runner

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.api = Mock(root=root, data=root)
        self.api.client.base_url = 'http://127.0.0.1:8188'
        self.api.settings = {'omni': {'gpu_pci': '0000:03:00.0'}, 'wait_timeout': 2}
        self.api.runtime.submitting.side_effect = lambda *args: nullcontext()
        self.runner_module = runner
        self.multiref_module = multiref
        self.image_jobs = Mock()
        self.image_jobs.pending_created.return_value = None
        self.images = []
        for color in ('red', 'blue', 'green'):
            with Image.new('RGB', (4, 4), color) as image, BytesIO() as buf:
                image.save(buf, 'PNG')
                self.images.append(base64.b64encode(buf.getvalue()).decode('ascii'))
        self.request = {'prompt': 'A synthetic cube <Picture 1>',
                        'first_frame': self.images[0], 'last_frame': self.images[1]}
        self.mixed = self.request | {'reference_images': [self.images[0], self.images[2]]}
        self.open()

    def open(self, *, mixed=False, limits=None):
        self.api.settings['omni'].update(multiref_enabled=mixed, output_dimensions=limits)
        self.base_runner = self.runner_module.OmniRunner(self.api)
        self.mixed_runner = self.multiref_module.OmniMultirefRunner(self.api)
        self.jobs = Jobs(self.api.data, [self.base_runner, self.mixed_runner], 10)

    def submit(self, key, runner, payload):
        return self.jobs.submit('client', key, runner.workflow, payload)

    def assert_job_error(self, status, code, key, runner, payload):
        with self.assertRaises(JobError) as raised:
            self.submit(key, runner, payload)
        self.assertEqual((raised.exception.status, raised.exception.code), (status, code))

    def test_default_admission_and_idempotency_for_both_workflows(self):
        original = self.submit('base', self.base_runner, self.request)
        self.assertEqual(original, self.submit('base', self.base_runner, self.request | {'resolution': '0768 X 0448'}))
        self.assert_job_error(400, 'invalid_request', 'wide', self.base_runner, self.request | {'resolution': '832x480'})
        self.assert_job_error(400, 'unknown_workflow', 'mixed', self.mixed_runner, self.mixed)
        self.open(mixed=True, limits=dimensions)
        for name, runner, payload in (('base', self.base_runner, self.request), ('mixed', self.mixed_runner, self.mixed)):
            default = self.submit(name, runner, payload)
            self.assertEqual(default, self.submit(name, runner, payload | {'resolution': '768×448'}))
            wide = self.submit(name + '-wide', runner, payload | {'resolution': '800×448'})
            self.assertEqual(wide, self.submit(name + '-wide', runner, payload | {'resolution': '800x448'}))
            self.assert_job_error(409, 'request_conflict', name, runner, payload | {'resolution': '800x448'})
            for resolution in (None, '', '0x480', '768.0x448', [768, 448], '790x448', '832x512'):
                with self.subTest(workflow=name, resolution=resolution):
                    self.assert_job_error(400, 'invalid_request', 'bad-size', runner, payload | {'resolution': resolution})
        self.assert_job_error(409, 'request_conflict', 'mixed', self.mixed_runner,
                              self.mixed | {'reference_images': list(reversed(self.mixed['reference_images']))})

    def test_invalid_reference_requests_are_rejected(self):
        self.open(mixed=True)
        self.assertEqual(self.submit('nine', self.mixed_runner, self.mixed | {
            'reference_images': self.images * 3, 'prompt': '<Picture 9>',
        })['state'], 'queued')
        for change in (
            {'reference_images': []}, {'reference_images': self.images * 3 + self.images[:1]},
            {'reference_images': [False]}, {'prompt': '<Picture 3>'}, {'prompt': '<Picture 0>'}, {'other': True},
        ):
            with self.subTest(change=change.keys()):
                self.assert_job_error(400, 'invalid_request', 'bad-ref', self.mixed_runner, self.mixed | change)

    def test_graphs_keep_guides_order_and_sampling_at_every_size(self):
        task_id = str(uuid4())
        first, last = 'inputs/first.png', 'inputs/last.png'
        baseline = compiler.compile_graph(task_id, '<Picture 1>', 7, first, last)
        multiref = self.multiref_module.compile_graph
        self.assertEqual(baseline, multiref(task_id, '<Picture 1>', 7, first, last, [first]))
        for resolution in ('768x448', '800x448', '832x480'):
            width, height = compiler.parse_resolution(resolution)
            base = compiler.compile_graph(task_id, '<Picture 1>', 7, first, last, resolution=resolution)
            for count in (1, 9):
                references = [f'inputs/ref-{index}.png' for index in range(count)]
                graph = multiref(task_id, f'<Picture {count}>', 7, first, last, references, resolution)
                for compiled in (base, graph):
                    inputs = compiled['136']['inputs']
                    self.assertEqual((inputs['width'], inputs['height'], inputs['length']), (width, height, 124))
                    self.assertEqual(compiled['130']['inputs']['fps'], 24)
                    for node in ('123', '124', '126', '1090', '1091', '1100', '1101'):
                        self.assertEqual(compiled[node], baseline[node])
                for index, path in enumerate(references):
                    loader = str(1000 + index)
                    self.assertEqual(graph[loader]['inputs']['image'], path)
                    self.assertEqual(graph['136']['inputs'][f'ref_images.ref_image_{index}'], [loader, 0])

    def test_live_bounds_and_ninth_socket_are_checked(self):
        comfy_type = 'MiniMaxH3ReferenceToVideo'
        template = {'prefix': 'ref_image_', 'max': 9, 'input': {'required': {'image': ['IMAGE']}}}
        width, height = {'min': 768, 'max': 832}, {'min': 448, 'max': 480}
        schemas = {
            comfy_type: {'input': {'required': {'width': ['INT', width], 'height': ['INT', height]}, 'optional': {
                'ref_images': ['COMFY_AUTOGROW_V3', {'template': template}],
            }}},
            'LoadImage': {'input': {'required': {'image': ['STRING']}}, 'output': ['IMAGE']},
        }
        client = Mock()
        client.request.side_effect = lambda url, **kwargs: {url.split('/')[-1]: schemas[url.split('/')[-1]]}
        graph = {'136': {'class_type': comfy_type, 'inputs': {
            'width': 832, 'height': 480, 'ref_images.ref_image_8': ['1008', 0],
        }}, '1008': {'class_type': 'LoadImage', 'inputs': {'image': 'inputs/ref-8.png'}}}
        compiler.check_live(client, graph)
        for bounds, field, invalid in ((width, 'width', 768), (height, 'height', 448), (template, 'ref_image_8', 8)):
            old_max = bounds['max']
            bounds['max'] = invalid
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                compiler.check_live(client, graph)
            bounds['max'] = old_max

    def test_disabling_admission_keeps_results_and_fails_queued_jobs(self):
        self.open(mixed=True, limits=dimensions)
        pending = self.submit('queued', self.mixed_runner, self.mixed | {'resolution': '832x480'})
        done = self.submit('done', self.mixed_runner, self.mixed)
        output = self.mixed_runner.result_path(done['task_id'])
        output.parent.mkdir()
        output.write_bytes(b'synthetic fixture')
        result = {'bytes': output.stat().st_size, 'sha256': sha256(output.read_bytes()).hexdigest()}
        self.jobs._update(done['task_id'], 'completed', result=result)
        self.open()
        self.mixed_runner.start = Mock()
        dispatch_tick(self.image_jobs, self.jobs)
        task = self.jobs.status('client', pending['task_id'])
        self.assertEqual((task['state'], task['error_code']), ('failed', 'workflow_unavailable'))
        self.mixed_runner.start.assert_not_called()
        self.assertEqual(self.jobs.result('client', done['task_id']), (output, result))
        self.assertEqual(self.submit('done', self.mixed_runner, self.mixed)['state'], 'completed')

    def test_legacy_versions_dispatch_with_the_recorded_dimensions(self):
        self.open(mixed=True, limits=dimensions)
        snapshot_hash = compiler.snapshot()[0]['snapshot_sha256']
        mixed_hash = sha256(f'{self.mixed_runner.workflow}:{snapshot_hash}'.encode('ascii')).hexdigest()
        for executor, payload, legacy_version in (
            (self.base_runner, self.request, snapshot_hash),
            (self.mixed_runner, self.mixed | {'resolution': '832x480'}, mixed_hash),
        ):
            with self.subTest(workflow=executor.workflow):
                task = self.submit(executor.workflow, executor, payload)
                self.assertNotEqual(legacy_version, executor.version)
                with self.jobs.store.transaction() as db:
                    db.execute('UPDATE jobs SET version=? WHERE task_id=?', (legacy_version, task['task_id']))
                executor.start = Mock()
                dispatch_tick(self.image_jobs, self.jobs)
                row, normalized, *_ = executor.start.call_args.args
                self.assertEqual(row['version'], legacy_version)
                self.assertEqual(normalized.get('resolution'), payload.get('resolution'))
                self.jobs._update(task['task_id'], 'failed')

    def test_staged_receipt_and_rejected_submission(self):
        self.open(mixed=True, limits=dimensions)
        executor = self.mixed_runner
        executor._require_ready = Mock()
        task = self.submit('stage', executor, self.mixed | {'resolution': '832x480'})
        task_id = task['task_id']
        mod = self.runner_module
        with patch.object(mod, 'check_live'), patch.object(mod.subprocess, 'Popen') as launch:
            dispatch_tick(self.image_jobs, self.jobs)
        self.assertEqual(launch.call_args.args[0][1:3], ['-m', self.multiref_module.__name__])
        scope = executor.scope(task_id)
        receipt = read_json(scope / 'receipt.json')
        self.assertEqual((receipt['width'], receipt['height']), (832, 480))
        graph = read_json(scope / 'graph.json')
        self.assertEqual(graph['1000']['inputs']['image'], graph['1090']['inputs']['image'])
        self.assertEqual(len(list(scope.glob('*.png'))), 3)

        executor.client.upload.side_effect = lambda source, job, stem, namespace: f'{namespace}/{job}/{stem}.png'

        def reject(path, *args, **kwargs):
            if path == '/prompt':
                raise APIError(400, 'synthetic input rejection')
            if path.startswith('/view?'):
                filename = parse_qs(urlsplit(path).query)['filename'][0]
                return (scope / filename).read_bytes()
            raise AssertionError(path)

        executor.client.request.side_effect = reject
        receipt['template_version'] = executor.compatible_versions[1]
        write_json(scope / 'receipt.json', receipt)
        with patch.object(mod.thermal_guard, 'sample', return_value={}), patch.object(mod.thermal_guard, 'tick', return_value=False):
            executor.worker(task_id)
        self.assertEqual(executor.client.upload.call_count, 3)
        self.assertEqual(executor.status(task_id)['error_code'], 'prompt_rejected')
        dispatch_tick(self.image_jobs, self.jobs)
        self.assertEqual(self.jobs.status('client', task_id)['state'], 'failed')

    def test_http_uses_the_verified_grid_for_both_entry_points(self):
        from httpx2 import ASGITransport, AsyncClient
        from starlette.applications import Starlette
        from comfy_workflow_api.gateway.protocols.native_http import routes

        self.open(mixed=True, limits=dimensions)
        app = Starlette(routes=routes(self.jobs, {'client': 'synthetic-token'}, lambda: True))

        async def check_http():
            async with AsyncClient(transport=ASGITransport(app), base_url='http://test', trust_env=False) as client:
                for executor, payload in ((self.base_runner, self.request), (self.mixed_runner, self.mixed)):
                    headers = {'Authorization': 'Bearer synthetic-token', 'Idempotency-Key': executor.workflow}
                    rejected = await client.post('/api/v1/jobs', headers=headers, json={
                        'workflow': executor.workflow, 'input': payload | {'resolution': '800x512'},
                    })
                    self.assertEqual(rejected.status_code, 400)
                    self.assertEqual(rejected.json()['error']['code'], 'invalid_request')
                    accepted = await client.post('/api/v1/jobs', headers=headers, json={
                        'workflow': executor.workflow, 'input': payload | {'resolution': '800×448'},
                    })
                    self.assertEqual(accepted.status_code, 202)
                    self.assertEqual(accepted.json()['workflow'], executor.workflow)

        asyncio.run(check_http())

    def test_receipt_dimensions_and_legacy_defaults_reach_mp4_validation(self):
        executor = self.base_runner
        executor.client.request.return_value = b'\0\0\0\x18ftypfixture'
        with patch.object(self.runner_module, 'service_paths', return_value=(self.api.root, None, None)), \
                patch.object(self.runner_module, 'verify_mp4') as verify:
            for metadata, expected in (({}, (768, 448)), ({'width': 800, 'height': 448}, (800, 448))):
                task_id = str(uuid4())
                executor.scope(task_id).mkdir()
                executor.result(task_id, {'filename': 'clip_001.mp4', **metadata})
                self.assertEqual(verify.call_args.args[2:], expected)


class OmniVideoTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires local ffmpeg and ffprobe')
    def test_synthetic_video_dimensions_are_decoded(self):
        with TemporaryDirectory() as directory:
            for width, height in ((768, 448), (800, 448), (832, 480)):
                path = Path(directory) / f'{width}.mp4'
                subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi',
                                '-i', f'color=c=red:s={width}x{height}:r=24', '-frames:v', '124',
                                '-c:v', 'mpeg4', '-threads', '1', str(path)], check=True, timeout=20)
                video.verify_mp4(path, sys.executable, width, height)
                with self.assertRaisesRegex(ValueError, 'decodable'):
                    video.verify_mp4(path, sys.executable, width + 32, height)

    def test_pyav_receives_dimensions_and_reports_invalid_usage(self):
        path = Path('synthetic.mp4')
        with patch.object(video.subprocess, 'check_output', side_effect=FileNotFoundError), \
                patch.object(video.subprocess, 'run', return_value=Mock(returncode=0)) as run:
            video.verify_mp4(path, sys.executable, 800, 448)
            self.assertEqual(run.call_args.args[0][-4:], ['--inspect-mp4', path, '800', '448'])
            run.return_value.returncode = 2
            with self.assertRaises(ValueError):
                video.verify_mp4(path, sys.executable, 800, 448)
