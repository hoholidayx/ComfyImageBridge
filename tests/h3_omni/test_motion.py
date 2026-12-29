"""Offline Motion acceptance with synthetic MP4s and AV safetensors, never ComfyUI."""

import asyncio
from base64 import b64encode
from contextlib import nullcontext
import json
import math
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
from comfy_workflow_api.gateway.native.jobs import JobError
from comfy_workflow_api.gateway.protocols.mcp_status import VideoStatus
from comfy_workflow_api.shared.queues import native_queue
from comfy_workflow_api.storage import read_json
from comfy_workflow_api.workflows.h3_omni.motion import WORKFLOW, graph
from comfy_workflow_api.workflows.h3_omni.compiler import snapshot
from gateway.test_mcp_server import FakeImageJobs
from support.fixtures import ROBOT


def av(path, raw, follow):
    header = {
        '__metadata__': {
            'format': 'h3_motion_context_av_v1',
            'pin_frames': '22' if follow else '0',
            'geiru_drop': '17',
        }
    }
    offset = 0
    for name, shape in [
        ('video', [1, 24, 2 + (raw - 5) // 17 * 5, 6, 4]),
        ('audio', [1, 32, 2, round(raw / 24 * 40)]),
    ]:
        end = offset + math.prod(shape) * 4
        header[name] = dict(shape=shape, dtype='F32', data_offsets=[offset, end])
        offset = end
    data = json.dumps(header).encode()
    data += b' ' * (-len(data) % 8)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(len(data).to_bytes(8, 'little') + data + bytes(offset))


class MotionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.api = Mock()
        self.api.runtime.accepting.side_effect = lambda _: nullcontext()
        self.api.data = root / 'bridge/data'
        self.comfy = root / 'comfy'
        (self.comfy / 'runtime/ComfyUI_windows_portable/ComfyUI/input').mkdir(parents=True)
        (self.comfy / 'output').mkdir()
        self.weights = self.comfy / 'models'
        nodes = snapshot()[1]
        for k, d, arg in [
            ('127', 'diffusion_models', 'unet_name'),
            ('128', 'text_encoders', 'clip_name'),
            ('119', 'vae', 'vae_name'),
            ('120', 'vae', 'vae_name'),
        ]:
            self.weight = self.weights / d / nodes[k]['inputs'][arg]
            self.weight.parent.mkdir(exist_ok=True, parents=True)
            self.weight.write_bytes(b'fixture')
        self.api.settings = {
            'omni': {
                'enabled': True,
                'multiref_enabled': True,
                'motion': {
                    'enabled': True,
                    'models_dir': str(self.weights),
                    'output_dir': str(self.comfy / 'output'),
                },
                'image_resource_limits': [
                    {
                        'resolution': '480x704',
                        'prepared_pixels': 1000000,
                        'conditioning_pixels': 1000000,
                        'seconds': 130,
                    }
                ],
            },
            'gateway': {'max_pending_tasks': 8},
            'environment_monitor': {'auto_start': False},
            'wait_timeout': 30,
        }
        self.enterContext(patch('comfy_workflow_api.workflows.video.runner.host.pci', return_value=None))
        self.enterContext(patch('comfy_workflow_api.workflows.video.runner.host.video_python', return_value=None))
        self.start = dict(
            prompt='A robot moves',
            first_frame=b64encode(ROBOT).decode(),
            resolution='64x96',
            continuation={'action': 'start'},
        )
        self.restart()

    def restart(self):
        self.jobs = native_queue(self.api, None, retake=False)
        self.runner = self.jobs.runners[WORKFLOW]

    def submit(self, payload, key=None):
        return self.jobs.submit(key or str(uuid4()), WORKFLOW, payload)

    def extend(self, parent, last=False):
        return dict(
            prompt='Continue',
            continuation=dict(
                action='extend',
                chain_id=parent['chain_id'],
                parent_segment_id=parent['segment_id'],
                last_clip=last,
            ),
        )

    def final(self, *parts):
        return dict(
            continuation=dict(
                action='finalize', chain_id=parts[0]['chain_id'], segment_ids=[p['segment_id'] for p in parts]
            )
        )

    def generate(self, request, key=None):
        item = self.submit(request, key)
        task = item['task_id']
        job, inputs = self.jobs.store.claim(task)
        payload = json.loads(job['payload'])
        scope = self.runner.scope(task)
        with patch.object(self.runner, 'check_graph'), patch.object(self.runner, '_require_ready'):
            self.runner._stage(scope, job, payload, inputs)
        raw = item['sampling_frames']
        follow = request['continuation']['action'] == 'extend'
        data = read_json(scope / 'graph.json')
        self.assertEqual('1100' in data, 'first_frame' in request)
        self.assertEqual('2001' in data, follow)
        self.assertEqual('1101' in data, 'last_frame' in request)
        link = ['1100' if 'first_frame' in request else '136', 0]
        for anchor in sorted(request.get('keyframes', []), key=lambda x: x['frame']):
            frame = anchor['frame']
            node = str(4000 + frame)
            inputs = data[node]['inputs']
            self.assertEqual(inputs['positive'], link)
            self.assertEqual(inputs['frame_idx'], frame - 1 + (22 if follow else 0))
            self.assertEqual(data[inputs['image'][0]]['class_type'], 'LoadImage')
            link = [node, 0]
        if 'last_frame' not in request:
            self.assertEqual(data['2000']['inputs']['conditioning'], link)
        else:
            guide = data['1101']['inputs']
            self.assertEqual(guide['positive'], link)
            self.assertEqual(data['2000']['inputs']['conditioning'], ['1101', 0])
            self.assertEqual(raw + guide['frame_idx'], item['frames'] - 1 + (22 if follow else 0))
            self.assertEqual(payload['reference_count'], len(request.get('reference_images') or [None]))
        self.assertNotIn('121', data)
        self.assertEqual(data['125']['inputs']['latent_image'], ['2000', 2])
        self.assertEqual(data['126']['inputs']['conditioning'], ['2000', 0])
        self.assertEqual(data['130']['inputs']['images'], ['2003', 0])
        self.assertEqual(data['143']['inputs']['selection'], 'vsa')
        self.assertEqual(data['136']['inputs']['length'], raw)
        self.assertEqual(item['render_pixel_frames'], 64 * 96 * raw)
        av(self.runner.stage_dir(task) / 'latent/clip_00001.safetensors', raw, follow)
        clip = self.api.data / f'{item["frames"]}.mp4'
        if not clip.exists():
            subprocess.run(
                [
                    'ffmpeg',
                    '-v',
                    'error',
                    '-f',
                    'lavfi',
                    '-i',
                    'color=blue:size=64x96:rate=24',
                    '-frames:v',
                    str(item['frames']),
                    '-c:v',
                    'libx264',
                    str(clip),
                ],
                check=True,
            )
        self.api.client.request.return_value = clip.read_bytes()
        self.runner._set_state(scope, 'collecting', filename='clip_00001_.mp4')
        self.jobs.observe_next()
        status = self.jobs.status(task)
        self.assertEqual(status['state'], 'completed', status)
        VideoStatus.model_validate(status, strict=True)
        return status

    def finish(self, task):
        self.jobs.observe_next()
        self.runner.local.join(15)
        return self.jobs.status(task['task_id'])

    def test_graph_lengths_and_validation(self):
        self.assertEqual(
            [
                graph.lengths({'continuation': c})
                for c in [dict(action='start'), dict(action='extend'), dict(action='extend', last_clip=True)]
            ],
            [(141, 124), (158, 119), (141, 119)],
        )
        for seconds in (0.1, 2, 5, 10):
            for c in ({'action': 'start'}, {'action': 'extend'}, {'action': 'extend', 'last_clip': True}):
                raw, frames = graph.lengths(dict(continuation=c, frames=math.ceil(seconds * 24)))
                self.assertEqual(raw % 17, 5)
                self.assertGreater(frames, 0)
        for extra in (
            {'last_frame': 'broken'},
            {'keyframes': 'bad'},
            {'keyframes': [{'image': self.start['first_frame'], 'frame': n} for n in [4, 4]]},
            {'keyframes': [{'frame': 2, 'image': 'broken'}]},
            {'keyframes': [{'frame': 124, 'image': self.start['first_frame']}], 'last_frame': self.start['first_frame']},
            *({'keyframes': [{'frame': n, 'image': self.start['first_frame']}]} for n in (True, 1, 0, 125, 2.5)),
            {'generate_audio': True},
            {'continuation': {'action': 'extend'}},
            {'continuation': {'action': 'start', 'last_clip': True}},
            {'continuation': {}},
            {'continuation': {'action': 'start', 'latent_path': '../bad'}},
        ):
            with self.assertRaises(JobError):
                self.submit(self.start | extra)
        self.assertIsNone(self.jobs.pending())

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_reference_start_keyframes_and_trim(self):
        start = self.start.copy()
        image = start.pop('first_frame')
        with self.assertRaises(JobError):
            self.submit(start)
        a = self.generate(start | dict(reference_images=[image]))
        keys = [dict(frame=f, image=image) for f in [45, 20]]
        req = self.extend(a) | dict(keyframes=keys, duration=3, last_frame=image)
        b = self.generate(req, 'anchors')
        self.assertEqual(self.submit(req | dict(keyframes=keys[::-1]), 'anchors')['task_id'], b['task_id'])
        with self.assertRaises(JobError) as conflict:
            self.submit(req | dict(keyframes=keys[:1]), 'anchors')
        self.assertEqual(conflict.exception.code, 'request_conflict')
        with self.assertRaisesRegex(JobError, '1..68'):
            self.submit(req | dict(keyframes=[dict(frame=69, image=image)]))
        self.generate(self.extend(b, True) | dict(keyframes=keys))
        for extra in (dict(last_frame=image), dict(keyframes=keys)):
            self.generate(start | extra)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_chain_replay_branch_restart_and_concat(self):
        a = self.generate(self.start, 'root')
        self.restart()
        b = self.generate(self.extend(a))
        b2 = self.generate(self.extend(a) | {'prompt': 'Retry', 'last_frame': self.start['first_frame']})
        self.assertNotEqual(b['segment_id'], b2['segment_id'])
        c = self.generate(self.extend(b2))
        d = self.generate(
            self.extend(c, True)
            | dict(last_frame=self.start['first_frame'], reference_images=[self.start['first_frame']] * 2)
        )
        for path in [(a, b, c, d), (a, b2, c), (a, c, d), (b2, c, d), (a, b, b, d)]:
            with self.assertRaises(JobError):
                self.submit(self.final(*path))
        req = self.final(a, b2, c, d)
        final = self.submit(req, 'join')
        self.assertIsNone(self.jobs.pending())
        with self.assertRaisesRegex(JobError, 'finalizing'):
            self.submit(self.extend(a))
        self.restart()
        out = self.finish(final)
        self.assertEqual(out['state'], 'completed', out)
        self.assertEqual(out['chain_state'], 'closed')
        self.assertEqual(out['result']['frames'], 481)
        self.assertEqual(out['result']['duration'], 481 / 24)
        self.assertTrue(self.jobs.result(out['task_id'])[0].is_file())
        self.assertTrue(self.jobs.result(b['task_id'])[0].is_file())
        self.assertEqual(self.submit(req, 'join')['task_id'], final['task_id'])
        self.assertEqual(self.submit(self.start, 'root')['segment_id'], a['segment_id'])
        with self.assertRaisesRegex(JobError, 'closed'):
            self.submit(self.extend(a))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_dispatch_revalidates_parent_and_recovers_published_segment(self):
        a = self.generate(self.start)
        task = a['task_id']
        mp4 = self.jobs.result(task)[0]
        # Simulate a restart between manifest publication and the native completion update.
        with self.jobs.store.transaction() as db:
            db.execute("UPDATE jobs SET state='collecting', result=NULL WHERE task_id=?", (task,))
        self.restart()
        self.api.client.request.reset_mock()
        self.jobs.observe_next()
        self.api.client.request.assert_not_called()
        self.assertEqual(self.jobs.status(task)['state'], 'completed')
        b = self.submit(self.extend(a))['task_id']
        c = self.submit(self.extend(a))['task_id']
        with self.assertRaises(JobError) as exc:
            self.submit(self.final(a, self.jobs.status(b)))
        self.assertEqual(exc.exception.code, 'chain_busy')
        latent = mp4.parent / 'av.safetensors'
        with (
            patch.object(self.runner, '_require_ready'),
            patch.object(self.runner, 'check_graph'),
            patch('comfy_workflow_api.workflows.video.runner.host.launch', return_value=False) as launch,
        ):
            self.jobs.dispatch(b, None)
            copy = self.runner.stage_dir(b) / 'parent/clip_00001.safetensors'
            self.assertEqual(copy.read_bytes(), latent.read_bytes())
            latent.write_bytes(b'corrupt')
            self.jobs.dispatch(c, None)
            launch.assert_called_once()
            self.assertEqual(self.jobs.status(c)['error_code'], 'motion_dependency_invalid')
            self.assertFalse(self.runner.scope(c).exists())

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_recovery_requires_inherited_references(self):
        task = self.generate(self.start)['task_id']
        (self.jobs.result(task)[0].parent / 'ref-0.png').unlink()
        with self.jobs.store.transaction() as db:
            db.execute("UPDATE jobs SET state='collecting', result=NULL WHERE task_id=?", (task,))
        self.restart()
        self.jobs.observe_next()
        self.assertEqual(self.jobs.status(task)['error_code'], 'result_invalid')
        self.assertIsNone(self.jobs.pending())

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_wrong_parent_and_changed_weights(self):
        a = self.generate(self.start)
        request = self.extend(a)
        for override in [dict(parent_segment_id=str(uuid4())), dict(chain_id=str(uuid4()))]:
            with self.assertRaises(JobError):
                self.submit(request | {'continuation': request['continuation'] | override})
        with self.assertRaises(JobError):
            self.submit(request | dict(resolution='96x96'))
        latent = self.jobs.result(a['task_id'])[0].parent / 'av.safetensors'
        latent.write_bytes(latent.read_bytes()[:-1])
        with self.assertRaises(JobError) as exc:
            self.submit(request)
        self.assertEqual(exc.exception.code, 'motion_dependency_invalid')
        self.weight.write_bytes(b'changed weights')
        with self.assertRaises(JobError) as exc:
            self.submit(request)
        self.assertEqual(exc.exception.code, 'parent_incompatible')
        self.assertIsNone(self.jobs.pending())

    def sweep(self, *, apply=True):
        from scripts.media_retention import Sweep

        sweep = Sweep(apply)
        sweep.data = self.api.data
        sweep.inputs = self.comfy / 'runtime/ComfyUI_windows_portable/ComfyUI/input'
        sweep.outputs = self.comfy / 'output'
        sweep.bridge_jobs(True)
        self.assertEqual(sweep.errors, [])
        return sweep.count

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_inflight_and_idle_cleanup(self):
        a = self.generate(self.start)
        task = a['task_id']
        mp4 = self.jobs.result(task)[0]
        latent = mp4.parent / 'av.safetensors'
        with self.jobs.store.transaction() as db:
            db.execute('UPDATE task_observations SET ended=1')
        self.sweep()
        self.assertTrue(mp4.exists() and latent.exists())
        candidate = self.submit(self.extend(a))
        with self.jobs.store.transaction() as db:
            db.execute('UPDATE motion_chains SET activity=1')
        self.sweep()
        self.assertTrue(mp4.exists() and latent.exists())
        self.jobs.cancel(candidate['task_id'])
        with self.jobs.store.transaction() as db:
            db.execute('UPDATE motion_chains SET activity=1')
        with self.jobs.download_pin(task):
            self.assertEqual(self.sweep()['motion_pinned'], 1)
        with self.assertRaises(JobError) as exc:
            self.submit(self.extend(a))
        self.assertEqual(exc.exception.code, 'chain_expired')
        preview = self.sweep(apply=False)
        self.assertTrue(mp4.exists() and latent.exists())
        result = self.sweep()
        self.assertEqual(preview['motion_latent_bytes'], result['motion_latent_bytes'])
        self.assertFalse(mp4.exists() or latent.exists())
        self.assertEqual(self.jobs.status(task)['state'], 'expired')
        self.assertEqual(self.sweep()['bytes'], 0)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_failure_preserves_parent_and_success_releases_only_latents(self):
        a = self.generate(self.start)
        b = self.generate(self.extend(a, True))
        final = self.final(a, b)
        with patch('comfy_workflow_api.workflows.h3_omni.motion.finalize.run', side_effect=OSError):
            failure = self.finish(self.submit(final))
        self.assertEqual(failure['state'], 'failed')
        path = self.jobs.result(a['task_id'])[0]
        latent = path.parent / 'av.safetensors'
        self.sweep()
        self.assertTrue(latent.is_file())
        self.restart()
        final_job = self.finish(self.submit(final))
        self.assertEqual(final_job['state'], 'completed')
        self.sweep()
        self.assertFalse(latent.exists())
        self.assertTrue(path.is_file())
        self.assertTrue(self.jobs.result(final_job['task_id'])[0].is_file())
        self.assertEqual(self.sweep()['bytes'], 0)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
    def test_http_mcp_shared_ids(self):
        guided = self.start | {'last_frame': self.start['first_frame'], 'keyframes': [dict(frame=44, image=self.start['first_frame'])]}
        a = self.generate(guided, 'origin')
        with self.assertRaises(JobError) as conflict:
            self.submit(self.start, 'origin')
        self.assertEqual(conflict.exception.code, 'request_conflict')
        b = self.generate(self.extend(a, True))
        app = create_app(FakeImageJobs(), host='127.0.0.1', port=8787, native_jobs=self.jobs)
        base = 'http://127.0.0.1:8787'

        async def check():
            async with app.router.lifespan_context(app):
                async with (
                    AsyncClient(base_url=base, transport=ASGITransport(app), trust_env=False) as http,
                    AsyncClient(transport=ASGITransport(app), trust_env=False) as transport,
                    Client(streamable_http_client(f'{base}/mcp', http_client=transport)) as client,
                ):
                    spec = (await http.get('/api/v1/video/capabilities')).json()
                    self.assertEqual(spec['models']['minimax-h3-omni']['continuation']['workflow'], WORKFLOW)
                    self.assertIn('keyframes', spec['models']['minimax-h3-omni']['continuation'])
                    self.assertIn('last_frame', spec['models']['minimax-h3-omni']['continuation'])
                    replay = await client.call_tool(
                        'video_submit',
                        dict(
                            guided, request_id='origin', continuation={'action': 'start', 'last_clip': False}
                        ),
                    )
                    self.assertEqual(replay.structured_content['segment_id'], a['task_id'])
                    bad = await client.call_tool(
                        'video_submit', dict(request_id='bad', model='minimax-h3-dwd', **self.start)
                    )
                    self.assertTrue(bad.is_error)
                    req = self.final(a, b)
                    task = await client.call_tool(
                        'video_finalize',
                        dict(
                            request_id='merge',
                            chain_id=a['chain_id'],
                            segment_ids=req['continuation']['segment_ids'],
                        ),
                    )
                    self.assertFalse(task.is_error, task)
                    submission = await http.post(
                        '/api/v1/jobs',
                        headers={'Idempotency-Key': 'merge'},
                        json={'workflow': WORKFLOW, 'input': req},
                    )
                    self.assertEqual(submission.json()['task_id'], task.structured_content['task_id'])
                    done = self.finish(submission.json())
                    result = await client.call_tool('video_result', dict(task_id=done['task_id']))
                    self.assertEqual(result.structured_content['frames'], 243)
                    download = await http.get(result.structured_content['download_path'])
                    self.assertEqual(len(download.content), done['result']['bytes'])

        asyncio.run(check())
