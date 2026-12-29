import asyncio
from base64 import b64encode
from contextlib import asynccontextmanager, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from httpx2 import ASGITransport, AsyncClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from comfy_workflow_api.gateway.app import create_app
from comfy_workflow_api.gateway.native.jobs import JobError, request_fingerprint
from comfy_workflow_api.gateway.protocols.mcp_status import VideoStatus
from comfy_workflow_api.gateway.protocols.mcp_video import submission_schema
from comfy_workflow_api.shared.queues import native_queue
from comfy_workflow_api.storage import read_json
from comfy_workflow_api.workflows.h3_dwd import compiler
from comfy_workflow_api.workflows.h3_dwd.config import configure
from comfy_workflow_api.workflows.image_jobs.service import ImageJobs
from comfy_workflow_api.workflows.video import mp4
from gateway.test_mcp_server import FakeImageJobs
from support.fixtures import ROBOT


class DwdTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api.runtime.accepting.side_effect = lambda *_: nullcontext()
        self.api.settings = {'omni': {'enabled': False}, 'h3_dwd': {'enabled': True, 'resource_limits': [
            {'resolution': '486x864', 'seconds': 38}, {'resolution': '736x1280', 'seconds': 103},
        ]}, 'gateway': {'max_pending_tasks': 8}, 'environment_monitor': {'auto_start': False}, 'wait_timeout': 30}
        self.enterContext(patch('comfy_workflow_api.workflows.video.runner.host.pci', return_value=None))
        self.payload = {'first_frame': b64encode(ROBOT).decode(), 'prompt': 'A blue geometric robot waves',
                        'resolution': '720x1280'}

    def test_compiles_all_frame_modes_and_preserves_fixed_sampling(self):
        manifest, original = compiler.snapshot()
        self.assertEqual((manifest['steps'], manifest['frames']), (2, 124))
        for first, last, generate_audio in (
                ('frozen/first.png', None, True), (None, 'frozen/last.png', True),
                ('frozen/first.png', 'frozen/last.png', True), ('frozen/first.png', 'frozen/last.png', False)):
            with self.subTest(first=first, last=last, audio=generate_audio):
                graph = compiler.compile_graph(str(uuid4()), 'A blue circle', 8, first, '720x1280',
                                               last=last, generate_audio=generate_audio)
                inputs = graph['136']['inputs']
                self.assertEqual((inputs['width'], inputs['height'], inputs['length']), (736, 1280, 124))
                self.assertEqual('first_frame' in inputs, first is not None)
                self.assertEqual('last_frame' in inputs, last is not None)
                self.assertEqual('1090' in graph, first is not None)
                self.assertEqual(graph['1160']['inputs']['width'], 720)
                self.assertEqual(graph['130']['inputs']['fps'], 24)
                self.assertEqual(graph['122']['class_type'], 'DWD Decode')
                self.assertEqual(graph['124'], original['124'])
                self.assertEqual(graph['143'], original['143'])
                self.assertEqual('audio' in graph['130']['inputs'], generate_audio)
                if generate_audio:
                    self.assertEqual(graph['121']['inputs']['samples'], graph['122']['inputs']['samples'])
                else:
                    self.assertNotIn('120', graph)
                    self.assertNotIn('121', graph)

    def test_dwd_only_admission_and_replay_keep_frozen_model_and_size(self):
        configure(self.api.settings, supported=True)
        native = native_queue(self.api, None, retake=False)
        self.assertEqual(set(native.runners), {compiler.workflow_id})
        self.assertIsNone(native.video_models.default)
        request = self.payload | {'resolution': '719x1280'}
        task = native.submit('abc', compiler.workflow_id, request)
        self.assertEqual(task['actual_resolution'], '720x1280')
        self.assertEqual(task['render_resolution'], '736x1280')
        self.assertEqual(task['render_adjustment'], 'h3_render_grid')
        self.assertEqual(task['estimated_seconds'], 103)
        self.assertEqual(task['warnings'][1]['code'], 'source_below_hd')
        self.assertEqual(task['image_sizes']['first_png'], '320x256')
        self.assertEqual(task['warnings'][0]['reasons'], ['mp4_even_dimensions'])
        self.assertEqual(native.submit('abc', compiler.workflow_id, request), task)
        self.assertEqual(native.submit('abc', compiler.workflow_id, request | {'generate_audio': True}), task)
        with native.store.transaction() as db:
            row = native.store.find(db, task['task_id'])
        frozen = json.loads(row['payload'])
        self.assertEqual(row['version'], task['version'])
        self.assertEqual(frozen['resolution'], task['actual_resolution'])
        runner = native.runners[compiler.workflow_id]
        scope = runner.scope(task['task_id'])
        with patch.object(runner, 'check_graph'):
            runner._stage(scope, row, frozen, {'first_png': ROBOT})
        receipt = read_json(scope / 'receipt.json')
        self.assertTrue(task['generate_audio'])
        self.assertTrue(receipt['require_audio'])
        self.assertNotIn('forbid_audio', receipt)
        with self.assertRaises(JobError) as error:
            native.submit('abc', compiler.workflow_id, request | {'generate_audio': False})
        self.assertEqual(error.exception.code, 'request_conflict')
        silent = native.submit('silent', compiler.workflow_id,
                               request | {'generate_audio': False, 'last_frame': request['first_frame']})
        self.assertFalse(silent['generate_audio'])
        self.assertEqual(silent['image_count'], 2)
        self.assertEqual(silent['conditioning_pixels'], 2 * task['conditioning_pixels'])
        with native.store.transaction() as db:
            silent_row = native.store.find(db, silent['task_id'])
        silent_scope = runner.scope(silent['task_id'])
        with patch.object(runner, 'check_graph'):
            runner._stage(silent_scope, silent_row, json.loads(silent_row['payload']), {'first_png': ROBOT, 'last_png': ROBOT})
        silent_receipt = read_json(silent_scope / 'receipt.json')
        self.assertTrue(silent_receipt['forbid_audio'])
        self.assertFalse(silent_receipt['require_audio'])

    def test_replays_legacy_silent_jobs_when_audio_is_explicitly_disabled(self):
        native = native_queue(self.api, None, retake=False)
        runner = native.runners[compiler.workflow_id]
        payload, sources = runner.normalize(self.payload)
        payload.pop('generate_audio')
        task = str(uuid4())
        fingerprint = request_fingerprint(compiler.workflow_id, payload, {'first_png': sha256(ROBOT).hexdigest()})
        with native.store.transaction(immediate=True) as db:
            native.store.insert(db, task, 'old', fingerprint, compiler.workflow_id, 'old-version',
                                payload | {'preparation': {'requested_resolution': '720x1280',
                                                           'actual_resolution': '720x1280', 'warnings': [],
                                                           'resource_policy': True}}, 8, sources)
        replay = native.submit('old', compiler.workflow_id, self.payload | {'generate_audio': False})
        self.assertEqual(replay['task_id'], task)
        with self.assertRaises(JobError) as error:
            native.submit('old', compiler.workflow_id, self.payload)
        self.assertEqual(error.exception.code, 'request_conflict')

    def test_measured_aspect_default_and_disabled_model_keep_existing_result(self):
        self.api.settings['omni'].update(enabled=True, multiref_enabled=True)
        native = native_queue(self.api, None, retake=False)
        request = {key: value for key, value in self.payload.items() if key != 'resolution'}
        task = native.submit('portrait', compiler.workflow_id, request | {'aspect_ratio': '18:32'})
        self.assertEqual(task['actual_resolution'], '486x864')
        task_id = task['task_id']
        restarted = native_queue(self.api, None, retake=False)
        self.assertEqual(restarted.submit('portrait', compiler.workflow_id, request | {'aspect_ratio': '9:16'}), task)
        path = restarted.runners[compiler.workflow_id].result_path(task_id)
        path.parent.mkdir()
        clip = b'fixture for a previously verified clip'
        path.write_bytes(clip)
        metadata = {'bytes': len(clip), 'sha256': sha256(clip).hexdigest()}
        restarted._update(task_id, 'completed', result=metadata)
        self.api.settings['h3_dwd']['enabled'] = False
        disabled = native_queue(self.api, None, retake=False)
        self.assertNotIn('minimax-h3-dwd', disabled.video_models.adapters)
        self.assertIn('minimax-h3-dwd', disabled.video_models.capabilities()['disabled_models'])
        self.assertEqual(disabled.result(task_id), (path, metadata))

    def test_dwd_rejects_sizes_and_material_outside_verified_profiles(self):
        native = native_queue(self.api, None, retake=False)
        for fields, expected in [
            ({'resolution': '1024x1024'}, 'resolution_unavailable'),
            ({'generate_audio': 'false'}, 'invalid_request'),
            ({'reference_images': [self.payload['first_frame']]}, 'invalid_request'),
            ({'reference_audios': []}, 'invalid_request'),
            ({'steps': 8}, 'invalid_request'),
        ]:
            with self.subTest(fields=fields), self.assertRaises(JobError) as error:
                native.submit('trial', compiler.workflow_id, self.payload | fields)
            self.assertEqual(error.exception.code, expected)
        self.assertIsNone(native.pending())
        with self.assertRaisesRegex(ValueError, 'Windows only'):
            configure(self.api.settings, supported=False)

    def test_custom_sizes_and_default_trials_use_dwd_timing_samples(self):
        self.api.settings['h3_dwd']['resource_limits'].append({'resolution': '864x486', 'seconds': 41})
        native = native_queue(self.api, None, retake=False)
        caps = native.video_models.capabilities()['models']['minimax-h3-dwd']
        self.assertEqual(caps['default_resolutions'], {'16:9': '864x486', '9:16': '486x864', '1:1': '480x480'})
        self.assertIn('1280x720', caps['presets'])
        self.assertNotIn('700x700', [profile['resolution'] for profile in caps['profiles']])
        request = {key: value for key, value in self.payload.items() if key != 'resolution'}
        for fields, actual, render, seconds in [
            ({'resolution': '1536x600'}, '1536x600', '1536x576', 103),
            ({'resolution': '576x1024'}, '576x1024', '576x1024', 103),
            ({'resolution': '1280x720'}, '1280x720', '1280x736', 103),
            ({'resolution': '701x701'}, '700x700', '672x672', 103),
            ({'aspect_ratio': '4:3'}, '640x480', '640x480', 41),
            ({'aspect_ratio': '1:1'}, '480x480', '480x480', 41),
        ]:
            with self.subTest(fields=fields):
                task = native.submit(actual, compiler.workflow_id, request | fields)
                self.assertEqual((task['actual_resolution'], task['render_resolution'], task['estimated_seconds']),
                                 (actual, render, seconds))
                self.assertEqual(task['render_pixel_frames'], task['conditioning_pixels'] * compiler.frames)
                graph = compiler.compile_graph(task['task_id'], request['prompt'], 8, 'frozen/first.png', actual)
                for node, size in (('136', render), ('1160', actual)):
                    inputs = graph[node]['inputs']
                    self.assertEqual((inputs['width'], inputs['height']), tuple(map(int, size.split('x'))))

    def test_time_grid_replay_and_aligned_budget(self):
        native = native_queue(self.api, None, retake=False)
        def submit(key, **fields):
            return native.submit(key, compiler.workflow_id, self.payload | fields)

        self.assertEqual(submit('old'), submit('old', frames=124))
        for bad in ({'duration': 0}, {'duration': 10.01}, {'frames': True}, {'frames': 3.5},
                    {'frames': 241}, {'frames': 1, 'duration': 1}):
            with self.subTest(bad=bad), self.assertRaises(JobError) as error:
                submit('bad', **bad)
            self.assertEqual(error.exception.code, 'invalid_request')
        for n, (seconds, requested, actual) in enumerate(((0.01, 1, 5), (2, 48, 56), (5, 120, 124),
                                                           (5.25, 126, 141), (10, 240, 243))):
            key = f'clip{n}'
            task = submit(key, duration=seconds, resolution='486x864')
            self.assertEqual(submit(key, frames=requested, resolution='486x864'), task)
            self.assertEqual((task['requested_frames'], task['frames'], task['duration']),
                             (requested, actual, actual / 24))
            self.assertEqual(task['render_pixel_frames'], actual * 480 * 864)
            with native.store.transaction() as db:
                row = native.store.find(db, task['task_id'])
            runner = native.runners[compiler.workflow_id]
            graph = runner.compile_task(row, json.loads(row['payload']), {'first_png': 'first.png'})
            self.assertEqual(graph['136']['inputs']['length'], actual)
            self.assertEqual(graph['130']['inputs']['audio'], ['121', 0])
        with self.assertRaises(JobError) as error:
            submit('old', duration=10)
        self.assertEqual(error.exception.status, 409)
        task = submit('long', duration=10)
        self.assertEqual(task['render_pixel_frames'], 736 * 1280 * 243)
        self.assertIn('timing_unverified', [w['code'] for w in task['warnings']])

    def test_trial_keeps_larger_guide(self):
        native = native_queue(self.api, None, retake=False)
        task = native.submit('tiny', compiler.workflow_id, self.payload | {'resolution': '128x128'})
        self.assertEqual(task['image_sizes']['first_png'], '320x256')
        self.assertEqual(task['warnings'], [])

    def test_dwd_measured_frames_and_old_grid_do_not_inflate_capacity(self):
        limits = self.api.settings['h3_dwd']['resource_limits']
        limits[-1]['resolution'] = '720x1280'
        native = native_queue(self.api, None, retake=False)
        runner = native.runners[compiler.workflow_id]
        unverified = native.submit('no-upgrade', compiler.workflow_id, self.payload)
        self.assertIsNone(unverified.get('estimated_seconds'))
        self.assertIn('timing_unverified', [w['code'] for w in unverified['warnings']])
        old = {'resolution': '720x1280', 'preparation': {
            'render_resolution': '704x1280', 'image_count': 1, 'prepared_pixels': 704 * 1280}}
        runner.check_admission(old)
        limits.append({'resolution': '736x1088', 'frames': 191, 'seconds': 155})
        with self.assertRaises(ValueError):
            configure(self.api.settings, supported=True)
        limits[-1]['frames'] = 192
        configure(self.api.settings, supported=True)
        native = native_queue(self.api, None, retake=False)
        task = native.submit('eight', compiler.workflow_id, self.payload | {
            'last_frame': self.payload['first_frame'], 'resolution': '720x1080', 'duration': 8})
        self.assertEqual(task['render_pixel_frames'], 736 * 1088 * 192)
        self.assertEqual(task['estimated_seconds'], 155)
        longer = native.submit('longer', compiler.workflow_id, self.payload | {'resolution': '720x1080', 'frames': 193})
        self.assertEqual(longer['frames'], 209)

    def test_over_budget_reports_the_limit_and_a_submittable_same_shape_size(self):
        native = native_queue(self.api, None, retake=False)
        request = self.payload | {'last_frame': self.payload['first_frame']}
        for resolution in ('1024x1024', '1300x730', '1281x720'):
            with self.subTest(resolution=resolution):
                with self.assertRaises(JobError) as error:
                    native.submit(resolution, compiler.workflow_id, request | {'resolution': resolution})
                self.assertEqual(error.exception.code, 'resolution_unavailable')
                self.assertIn('output_pixels', error.exception.details['limits'])
                suggestion = error.exception.details['suggested_resolution']
                task = native.submit('smaller-' + resolution, compiler.workflow_id, request | {'resolution': suggestion})
                self.assertEqual(task['actual_resolution'], suggestion)
                width, height = map(int, suggestion.split('x'))
                self.assertEqual(width == height, resolution == '1024x1024')
                self.assertEqual(set(task['image_sizes']), {'first_png', 'last_png'})

    def test_dwd_only_work_is_visible_ahead_of_an_image_task(self):
        self.api.settings.update(image_jobs={'max_pending_tasks': 8}, retention={'max_tasks': 8}, poll_interval=1)
        native = native_queue(self.api, None, retake=False)
        images = ImageJobs(self.api)
        with patch('time.time', return_value=100):
            native.submit('video', compiler.workflow_id, self.payload)
        task_id = str(uuid4())
        with patch('time.time', return_value=101):
            images.store.accept(task_id, 'digest', '{}', [], 8, context={'kind': 'image'})
        self.assertEqual(images.status(task_id)['status_detail']['queue'], {'scope': 'bridge_gpu', 'ahead': 1})

    def test_video_tool_fields_follow_enabled_modes(self):
        def schema():
            return submission_schema(native_queue(self.api, None).video_models.capabilities())

        dwd = schema()
        self.assertIn('model', dwd['required'])
        common = {'request_id', 'prompt', 'model', 'first_frame', 'last_frame', 'resolution'}
        self.assertEqual(set(dwd['properties']), common | {'aspect_ratio', 'generate_audio', 'duration', 'frames'})
        self.api.settings['h3_dwd']['enabled'] = False
        omni = self.api.settings['omni']
        omni.update(enabled=True, multiref_enabled=False)
        self.assertEqual(set(schema()['properties']), common)
        omni['multiref_enabled'] = True
        self.assertEqual(set(schema()['properties']), common | {'reference_images'})
        with patch('comfy_workflow_api.workflows.h3_omni.multiref.host.supports_av', True):
            omni['av_references_enabled'] = True
            media = {'reference_images', 'reference_videos', 'reference_audios'}
            self.assertEqual(set(schema()['properties']), common | media)
            omni.update(multiref_enabled=False, retake_profiles=[{'resolution': '768x448', 'min_frames': 96, 'max_frames': 124}])
            retake = schema()['properties']
            self.assertEqual(set(retake), common | media | {'mode', 'target_frames'})
            self.assertEqual(retake['reference_images']['anyOf'][0]['maxItems'], 1)

    def test_native_and_mcp_share_model_idempotency_and_result(self):
        self.api.settings['omni'].update(enabled=True, multiref_enabled=True, image_resource_limits=[
            {'resolution': '1280x736', 'prepared_pixels': 1_000_000, 'conditioning_pixels': 2_000_000, 'seconds': 172},
        ])
        native = native_queue(self.api, None, retake=False)
        app = create_app(FakeImageJobs(), host='127.0.0.1', port=8787, native_jobs=native)
        base = 'http://127.0.0.1:8787'

        async def check():
            async with app.router.lifespan_context(app):
                async with AsyncClient(base_url=base, transport=ASGITransport(app), trust_env=False) as http:
                    @asynccontextmanager
                    async def mcp(headers=None):
                        async with AsyncClient(transport=ASGITransport(app), headers=headers, trust_env=False) as transport:
                            async with Client(streamable_http_client(f'{base}/mcp', http_client=transport)) as client:
                                yield client

                    capabilities = (await http.get('/api/v1/video/capabilities')).json()
                    self.assertEqual(capabilities['default_model'], 'minimax-h3-omni')
                    dwd_caps = capabilities['models']['minimax-h3-dwd']
                    for model in capabilities['models'].values():
                        self.assertEqual(model['max_output_pixels'], 921600)
                        self.assertEqual(model['recommended_image_pixels'], 921600)
                        self.assertEqual(model['advisory_seconds'], 600)
                    self.assertEqual(dwd_caps['output_audio'], 'generated')
                    self.assertTrue(dwd_caps['generate_audio']['default'])
                    self.assertEqual(set(dwd_caps['modes']), {'first_frame', 'last_frame', 'first_and_last'})
                    invalid = {'prompt': 'A blue circle', 'first_frame': b64encode(ROBOT[:24]).decode()}
                    invalid_http = await http.post('/api/v1/jobs', headers={'Idempotency-Key': 'bad'},
                                                   json={'workflow': compiler.workflow_id, 'input': invalid})
                    self.assertEqual(invalid_http.status_code, 400)
                    self.assertEqual(invalid_http.json()['error']['code'], 'invalid_request')
                    async with mcp() as client:
                        self.assertIn('video_submit, video_status and video_result', client.instructions or '')
                        discovery = await client.call_tool('video_capabilities', {})
                        self.assertEqual(discovery.structured_content, capabilities)
                        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                        self.assertIn('status_detail', tools['video_status'].output_schema['required'])
                        fields = tools['video_submit'].input_schema['properties']
                        self.assertFalse({'mode', 'target_frames', 'reference_videos', 'reference_audios'} & fields.keys())
                        self.assertNotIn('default', fields['generate_audio'])
                        model = fields['model']
                        self.assertEqual(model['enum'], ['minimax-h3-omni', 'minimax-h3-dwd'])
                        guided = {'first_frame': self.payload['first_frame'], 'prompt': self.payload['prompt'],
                                  'request_id': 'omni', 'aspect_ratio': '16:9'}
                        default = await client.call_tool('video_submit', guided)
                        self.assertEqual(default.structured_content['actual_resolution'], '864x486')
                        for name in capabilities['models']:
                            hd = await client.call_tool('video_submit', guided | {
                                'model': name, 'request_id': name, 'resolution': '720x1280', 'duration': 10})
                            self.assertFalse(hd.is_error, hd)
                            self.assertEqual(hd.structured_content['frames'], 243)
                            self.assertEqual(hd.structured_content['actual_resolution'], '720x1280')
                            self.assertIn('timing_unverified', [w['code'] for w in hd.structured_content['warnings']])
                        replay_omni = await client.call_tool('video_submit', {
                            **guided, 'generate_audio': True,
                            'reference_images': [], 'reference_videos': [], 'reference_audios': [],
                        })
                        self.assertEqual(replay_omni.structured_content, default.structured_content)
                        for bad in ({'generate_audio': False}, {'generateAudio': True}, {'target_frames': 124},
                                    {'model': 'h3-dwd'}, {'reference_audios': ['bad']}, {'reference_videos': ['bad']}):
                            rejected = await client.call_tool('video_submit', guided | bad)
                            self.assertTrue(rejected.is_error)
                            self.assertEqual(rejected.structured_content['details']['field'], next(iter(bad)))
                            if 'generateAudio' in bad:
                                self.assertEqual(rejected.structured_content['details']['suggested_field'], 'generate_audio')
                        invalid_mcp = await client.call_tool('video_submit', invalid | {
                            'model': 'minimax-h3-dwd', 'request_id': 'bad',
                        })
                        self.assertEqual(invalid_mcp.structured_content['error_code'], 'invalid_request')
                        custom = self.payload | {'resolution': '576x1024'}
                        dwd_args = custom | {'model': 'minimax-h3-dwd', 'request_id': 'dwd'}
                        dwd = await client.call_tool('video_submit', dwd_args)
                        self.assertFalse(dwd.is_error, dwd)
                        empty = {'reference_images': [], 'reference_videos': [], 'reference_audios': []}
                        replay_dwd = await client.call_tool('video_submit', dwd_args | empty)
                        self.assertEqual(replay_dwd.structured_content, dwd.structured_content)
                        for key in empty:
                            rejected = await client.call_tool('video_submit', dwd_args | {key: [self.payload['first_frame']]})
                            self.assertEqual(rejected.structured_content['details']['field'], key)
                        large = await client.call_tool('video_submit', dwd_args | {'request_id': 'large', 'resolution': '1024x1024'})
                        self.assertEqual(large.structured_content['details']['suggested_resolution'], '960x960')
                        self.assertTrue(dwd.structured_content['generate_audio'])
                        self.assertEqual(dwd.structured_content['actual_resolution'], '576x1024')
                        task = dwd.structured_content['task_id']
                        self.assertEqual(default.structured_content['workflow'], 'h3-omni-hybrid-v1')
                        conflict = await client.call_tool('video_submit', dwd_args | {'request_id': 'omni'})
                        self.assertEqual(conflict.structured_content['error_code'], 'request_conflict')
                        omni_id = default.structured_content['task_id']
                        listing = await http.get('/api/v1/jobs?request_key=omni')
                        self.assertEqual([item['task_id'] for item in listing.json()['items']], [omni_id])
                        cancelled = await http.post(f'/api/v1/jobs/{omni_id}/cancel')
                        self.assertEqual(cancelled.json()['state'], 'cancelled')
                        resumed = await client.call_tool('video_status', {'task_id': omni_id})
                        self.assertEqual(resumed.structured_content['state'], 'cancelled')
                        replay = await http.post('/api/v1/jobs', headers={'Idempotency-Key': 'dwd'},
                                                 json={'workflow': compiler.workflow_id, 'input': custom})
                        self.assertEqual(replay.json()['task_id'], task)
                        path = native.runners[compiler.workflow_id].result_path(task)
                        path.parent.mkdir()
                        clip = b'synthetic already-verified clip'
                        path.write_bytes(clip)
                        native._update(task, 'completed', result={'bytes': len(clip), 'sha256': sha256(clip).hexdigest()})
                        status = await client.call_tool('video_status', {'task_id': task})
                        VideoStatus.model_validate(status.structured_content, strict=True)
                        self.assertEqual(status.structured_content['workflow'], compiler.workflow_id)
                        with patch('comfy_workflow_api.gateway.native.jobs.file_digest') as digest:
                            result = await client.call_tool('video_result', {'task_id': task})
                            digest.assert_not_called()
                        download = result.structured_content['download_path']
                        self.assertEqual((await http.get(download)).content, clip)
                        legacy = {'Authorization': 'Bearer obsolete'}
                        self.assertEqual((await http.get(download, headers=legacy)).content, clip)
                    async with mcp(legacy) as different:
                        again = await different.call_tool('video_result', {'task_id': task})
                        self.assertEqual(again.structured_content, result.structured_content)
                    path.write_bytes(b'x' * len(clip))
                    self.assertEqual((await http.get(download)).json()['error']['code'], 'result_unavailable')
                    path.unlink()
                    async with mcp() as client:
                        missing = await client.call_tool('video_result', {'task_id': task})
                        self.assertEqual(missing.structured_content['error_code'], 'result_unavailable')
                        with native.store.transaction() as db:
                            db.execute("UPDATE jobs SET state='expired',error_code='result_expired',"
                                       "result=NULL WHERE task_id=?", (task,))
                        self.assertEqual((await http.get(download)).json()['error']['code'], 'result_expired')
                        expired = await client.call_tool('video_result', {'task_id': task})
                        self.assertEqual(expired.structured_content['error_code'], 'result_expired')
                        replay = await client.call_tool('video_submit', dwd_args)
                        self.assertEqual(replay.structured_content['state'], 'expired')
                        self.assertEqual(replay.structured_content['task_id'], task)

        asyncio.run(check())

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires ffmpeg and ffprobe')
    def test_silent_mp4_contract_rejects_a_muxed_audio_stream(self):
        silent = self.api.data / 'silent.mp4'
        audible = self.api.data / 'audible.mp4'
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=blue:size=64x96:rate=24',
                        '-frames:v', '124', '-c:v', 'libx264', str(silent)], check=True)
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-i', str(silent), '-f', 'lavfi',
                        '-i', 'anullsrc=r=32000:cl=stereo', '-c:v', 'copy', '-c:a', 'aac', '-shortest',
                        str(audible)], check=True)
        mp4.verify_mp4(silent, None, 64, 96, forbid_audio=True)
        with self.assertRaisesRegex(ValueError, 'without any audio'):
            mp4.verify_mp4(audible, None, 64, 96, forbid_audio=True)
