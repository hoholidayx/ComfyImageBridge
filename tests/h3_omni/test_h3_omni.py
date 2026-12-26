import asyncio
import base64
from contextlib import nullcontext
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import wave

from comfy_workflow_api.client import APIError, Client
from comfy_workflow_api.gateway.dispatch import dispatch_tick
from comfy_workflow_api.gateway.native.jobs import JobError, Jobs
from comfy_workflow_api.settings import load_settings
from comfy_workflow_api.storage import read_json, write_json
from comfy_workflow_api.workflows.h3_omni import compiler, reference_media
from comfy_workflow_api.workflows.video import mp4 as video, runner as video_runner


dimensions = {
    'min_width': 768, 'max_width': 832, 'width_step': 32,
    'min_height': 448, 'max_height': 480, 'height_step': 32,
}


synthetic_mp4 = b'\0\0\0\x18ftypfixture'


def synthetic_wav(*, rate=32000, channels=1, width=2, count=64000):
    buffer = BytesIO()
    with wave.open(buffer, 'wb') as audio:
        audio.setparams((channels, width, rate, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\0' * (count * channels * width))
    return buffer.getvalue()


def solid_png(width, height):
    from PIL import Image

    with Image.new('1', (width, height)) as image, BytesIO() as buf:
        image.save(buf, 'PNG')
        return base64.b64encode(buf.getvalue()).decode('ascii')


class OmniSettingsTests(unittest.TestCase):
    def load(self, text):
        with TemporaryDirectory() as directory:
            config = Path(directory) / 'settings.toml'
            config.write_text(text)
            with patch.dict('os.environ', {'COMFY_BRIDGE_CONFIG': str(config)}):
                return load_settings(Path(directory))['omni']

    def test_output_dimensions_and_multiref_configuration(self):
        self.assertEqual(self.load(''), {'enabled': False, 'multiref_enabled': False,
                                         'av_references_enabled': False, 'max_total_image_pixels': 48_000_000})
        self.assertTrue(self.load('[omni]\nav_references_enabled = true')['av_references_enabled'])
        grid = '\n'.join(f'{key} = {value}' for key, value in dimensions.items())
        self.assertEqual(self.load('[omni.output_dimensions]\n' + grid)['output_dimensions'], dimensions)
        for config in (
            '[omni]\nmultiref_enabled = 1',
            '[omni]\nav_references_enabled = "yes"',
            '[omni.output_dimensions]\n' + grid.replace('width_step = 32', 'width_step = 0'),
            '[omni.output_dimensions]\n' + grid.replace('min_width = 768', 'min_width = 767'),
            '[omni.output_dimensions]\nmin_width = 768',
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                self.load(config)

    def test_pixel_budget_configuration_accepts_only_bounded_integers(self):
        for value in (1, 10_000_000, 48_000_000):
            self.assertEqual(self.load(f'[omni]\nmax_total_image_pixels = {value}')['max_total_image_pixels'], value)
        for value in ('0', '-1', '48000001', '1.0', 'true', '"48000000"'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'omni.max_total_image_pixels'):
                self.load(f'[omni]\nmax_total_image_pixels = {value}')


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

    def open(self, *, mixed=False, limits=None, av=False):
        self.api.settings['omni'].update(multiref_enabled=mixed, output_dimensions=limits,
                                         av_references_enabled=av)
        self.base_runner = self.runner_module.OmniRunner(self.api)
        self.mixed_runner = self.multiref_module.OmniMultirefRunner(self.api)
        self.jobs = Jobs(self.api.data, [self.base_runner, self.mixed_runner], 10)

    def submit(self, key, runner, payload):
        return self.jobs.submit(key, runner.workflow, payload)

    def assert_job_error(self, status, code, key, runner, payload):
        with self.assertRaises(JobError) as raised:
            self.submit(key, runner, payload)
        self.assertEqual((raised.exception.status, raised.exception.code), (status, code))

    def media_request(self):
        return self.mixed | {
            'reference_images': self.images[:1],
            'reference_videos': [base64.b64encode(synthetic_mp4).decode('ascii')],
            'reference_audios': [base64.b64encode(synthetic_wav()).decode('ascii')],
            'prompt': 'Follow <Picture 1>, <Video 1> and <Audio 1>',
        }

    def test_default_admission_and_idempotency_for_both_workflows(self):
        original = self.submit('base', self.base_runner, self.request)
        self.assertEqual(original, self.submit('base', self.base_runner, self.request | {'resolution': '0768 X 0448'}))
        fallback = self.submit('wide', self.base_runner, self.request | {'resolution': '832x480'})
        self.assertEqual(fallback['actual_resolution'], '768x448')
        self.assertEqual(fallback['warnings'], [{'code': 'resolution_adjusted', 'from': '832x480', 'to': '768x448'}])
        with patch.object(self.mixed_runner, 'image_resolution') as prepare:
            self.assert_job_error(400, 'unknown_workflow', 'mixed', self.mixed_runner, self.mixed)
            prepare.assert_not_called()
        self.open(mixed=True, limits=dimensions)
        for name, runner, payload in (('base', self.base_runner, self.request), ('mixed', self.mixed_runner, self.mixed)):
            default = self.submit(name, runner, payload)
            self.assertEqual(default, self.submit(name, runner, payload | {'resolution': '768×448'}))
            wide = self.submit(name + '-wide', runner, payload | {'resolution': '800×448'})
            self.assertEqual(wide, self.submit(name + '-wide', runner, payload | {'resolution': '800x448'}))
            self.assert_job_error(409, 'request_conflict', name, runner, payload | {'resolution': '800x448'})
            for resolution in (None, '', '0x480', '768.0x448', [768, 448]):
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

    def test_pure_image_budget_keeps_nine_1080p_refs_and_resizes_eleven_4k(self):
        self.open(mixed=True, limits=dimensions)
        uhd = solid_png(3840, 2160)
        hd = solid_png(1920, 1080)
        payload = self.mixed | {'first_frame': uhd, 'last_frame': uhd, 'reference_images': [hd] * 9,
                                'resolution': '832x480', 'prompt': 'Follow <Picture 9>'}
        accepted = self.submit('nine-hd', self.mixed_runner, payload)
        self.assertEqual(accepted['state'], 'queued')
        self.assertEqual([warning['slot'] for warning in accepted['warnings']], ['first_png', 'last_png'])
        resized = self.submit('eleven-uhd', self.mixed_runner, payload | {'reference_images': [uhd] * 9})
        self.assertEqual(len(resized['warnings']), 11)
        self.assertEqual({warning['to'] for warning in resized['warnings']}, {'2048x1152'})
        self.assertEqual(self.jobs.status(resized['task_id'])['warnings'], resized['warnings'])

    def test_exact_image_budgets_and_the_lower_deployment_limit(self):
        self.open(mixed=True, av=True)
        pure = solid_png(4000, 4000)
        payload = self.mixed | {'first_frame': pure, 'last_frame': pure, 'reference_images': [pure]}
        self.assertEqual(self.submit('pure-exact', self.mixed_runner, payload)['state'], 'queued')
        for source, working in (((4001, 4000), '2048x2047'), ((2215, 2215), '2048x2048')):
            with self.subTest(source=source):
                original = '{}x{}'.format(*source)
                bigger = self.submit('pure-' + original, self.mixed_runner,
                                     payload | {'reference_images': [solid_png(*source)]})
                self.assertEqual(bigger['warnings'][-1], {
                    'code': 'image_resized', 'slot': 'reference_png_0', 'from': original, 'to': working,
                })

        hd = solid_png(1920, 1080)
        av = self.media_request() | {'first_frame': hd, 'last_frame': hd, 'reference_images': [hd]}
        edge = solid_png(2000, 1500)
        av_exact = av | {'first_frame': edge, 'last_frame': edge, 'reference_images': [solid_png(2000, 1000)]}
        with patch.object(self.multiref_module, 'verify_reference_mp4') as inspect:
            self.assertEqual(self.submit('av-hd', self.mixed_runner, av)['state'], 'queued')
            self.assertEqual(self.submit('av-exact', self.mixed_runner, av_exact)['state'], 'queued')
            self.assert_job_error(400, 'invalid_request', 'av-over', self.mixed_runner,
                                  av_exact | {'reference_images': [solid_png(2001, 1000)]})
            self.api.settings['omni']['max_total_image_pixels'] = 7_999_999
            self.open(mixed=True, av=True)
            self.assert_job_error(400, 'invalid_request', 'av-host-cap', self.mixed_runner, av_exact)
            self.assertEqual(inspect.call_count, 2)

    def test_lower_budget_preserves_replay_and_dispatch_and_counts_each_request_slot(self):
        payload = self.request | {'last_frame': self.images[0]}
        accepted = self.submit('accepted-pngs', self.base_runner, payload)
        self.api.settings['omni']['max_total_image_pixels'] = 31
        self.open()
        with patch('comfy_workflow_api.media_input._verify_png') as complete_decode:
            self.assertEqual(accepted, self.submit('accepted-pngs', self.base_runner, payload))
            self.assert_job_error(409, 'request_conflict', 'accepted-pngs', self.base_runner, self.request)
        complete_decode.assert_not_called()
        smaller = self.submit('new-pngs', self.base_runner, payload)
        self.assertEqual([warning['to'] for warning in smaller['warnings']], ['3x3', '3x3'])
        self.base_runner.start = Mock()
        dispatch_tick(self.image_jobs, self.jobs)
        row, _, inputs, _ = self.base_runner.start.call_args.args
        self.assertEqual(row['task_id'], accepted['task_id'])
        self.assertEqual(inputs['first_png'], inputs['last_png'])

    def test_individual_limits_and_full_png_validation_still_apply(self):
        for first in (solid_png(8193, 1), solid_png(8000, 4001)):
            with patch('comfy_workflow_api.media_input._verify_png') as complete_decode:
                self.assert_job_error(400, 'invalid_request', 'single-over', self.base_runner,
                                      self.request | {'first_frame': first})
            complete_decode.assert_not_called()
        header_only = base64.b64encode(base64.b64decode(self.images[0])[:24]).decode('ascii')
        self.assert_job_error(400, 'invalid_request', 'truncated', self.base_runner,
                              self.request | {'first_frame': header_only})

    def test_single_guides_keep_their_frame_index_and_picture_roles(self):
        self.open(mixed=True)
        for runner, request in ((self.base_runner, self.request), (self.mixed_runner, self.mixed)):
            for missing, role, frame_index in (('last_frame', 'first_png', 0), ('first_frame', 'last_png', -1)):
                with self.subTest(workflow=runner.workflow, missing=missing):
                    payload, inputs = runner.normalize({key: value for key, value in request.items() if key != missing})
                    graph = runner.compile_task({'task_id': str(uuid4()), 'seed': 1}, payload,
                                                {slot: f'{slot}.png' for slot in inputs})
                    guides = [node['inputs'] for node in graph.values() if node['class_type'] == 'MiniMaxH3AddGuide']
                    self.assertEqual([(item['frame_idx'], item['positive']) for item in guides], [(frame_index, ['136', 0])])
                    self.assertEqual(graph['1000']['inputs']['image'],
                                     f"{'reference_png_0' if runner is self.mixed_runner else role}.png")
        self.assert_job_error(400, 'invalid_request', 'missing-both', self.base_runner, {'prompt': '<Picture 1>'})

    def test_measured_default_and_explicit_legacy_resolution_have_distinct_identity(self):
        original = self.submit('old', self.base_runner, self.request)
        self.api.settings['omni']['image_resource_limits'] = [
            {'resolution': '1280x736', 'prepared_pixels': 1_000_000, 'conditioning_pixels': 3_000_000, 'seconds': 172},
        ]
        self.open(mixed=True)
        self.assertEqual(self.base_runner.resource_profile.capabilities()['default_resolutions'],
                         {'16:9': '864x486', '9:16': '486x864', '1:1': '480x480'})
        explicit = self.request | {'resolution': '768x448'}
        implicit = self.request | {'aspect_ratio': '16:9'}
        self.assertEqual(self.submit('old', self.base_runner, explicit), original)
        current = self.submit('current', self.base_runner, implicit)
        self.assertEqual(current['actual_resolution'], '864x486')
        self.assertEqual(current['render_resolution'], '864x480')
        self.assertEqual(self.submit('current', self.base_runner, implicit | {'aspect_ratio': '32:18'}), current)
        self.assert_job_error(409, 'request_conflict', 'current', self.base_runner, explicit)
        self.assertEqual(self.submit('explicit', self.base_runner, explicit)['actual_resolution'], '768x448')

    def test_measured_image_workflows_mux_and_verify_generated_audio(self):
        self.api.settings['omni']['image_resource_limits'] = [
            {'resolution': '1280x736', 'prepared_pixels': 1_000_000, 'conditioning_pixels': 3_000_000, 'seconds': 172},
        ]
        self.open(mixed=True)
        guide = {'prompt': 'A wooden tap', 'first_frame': self.images[0], 'resolution': '1280x720', 'duration': 2}
        pure = {'prompt': 'A wooden tap', 'reference_images': self.images, 'resolution': '1280x720', 'frames': 48}
        module = self.runner_module
        with patch.object(module, 'check_live'), patch.object(video_runner.host, 'video_python', return_value=None), \
                patch.object(video_runner, 'verify_mp4') as verify:
            for runner, request in ((self.base_runner, guide), (self.mixed_runner, pure)):
                with self.subTest(workflow=runner.workflow):
                    accepted = self.submit(runner.workflow, runner, request)
                    task = accepted['task_id']
                    row, prepared = self.jobs.store.claim(task)
                    runner._stage(runner.scope(task), row, json.loads(row['payload']), prepared)
                    graph = read_json(runner.scope(task) / 'graph.json')
                    self.assertEqual(graph['136']['inputs']['length'], 56)
                    self.assertEqual(graph['136']['inputs']['height'], 736)
                    self.assertEqual(graph['1160']['inputs']['height'], 720)
                    self.assertEqual(graph['121']['class_type'], 'VAEDecodeAudio')
                    self.assertEqual(graph['130']['inputs']['audio'], ['121', 0])
                    self.assertNotIn('1130', graph)
                    receipt = read_json(runner.scope(task) / 'receipt.json')
                    runner.client.request.return_value = b'\0\0\0\x18ftypfixture'
                    runner.result(task, receipt | {'filename': 'clip_001.mp4'})
                    self.assertEqual(verify.call_args.args[2:], (1280, 720))
                    self.assertTrue(verify.call_args.kwargs['require_audio'])
                    self.assertEqual(verify.call_args.kwargs['frames'], 56)

    def test_measured_budget_accepts_ordered_small_slots_and_suggests_same_aspect(self):
        self.api.settings['omni']['image_resource_limits'] = [
            {'resolution': '700x700', 'prepared_pixels': 2_000_000, 'conditioning_pixels': 1_100_000, 'seconds': 205},
        ]
        self.open(mixed=True)
        request = self.request | {'reference_images': [solid_png(128, 128)] * 9, 'resolution': '701x701'}
        receipt = self.submit('wide-slots', self.mixed_runner, request)
        self.assertEqual((receipt['actual_resolution'], receipt['render_resolution']), ('700x700', '672x672'))
        self.assertEqual(receipt['prepared_pixels'], 9 * 128**2 + 2 * 4**2)
        self.assertEqual(receipt['conditioning_pixels'], 2 * 672**2 + 9 * 128**2)
        self.assertEqual(len(receipt['image_sizes']), 11)
        self.assertEqual(receipt['warnings'][0]['reasons'], ['mp4_even_dimensions'])
        self.assertTrue(receipt['slow'])
        with self.assertRaises(JobError) as rejected:
            self.submit('too-large', self.mixed_runner, request | {'resolution': '1024x1024'})
        self.assertEqual(rejected.exception.details['limits']['output_pixels']['limit'], 921600)
        suggestion = rejected.exception.details['suggested_resolution']
        self.assertEqual(suggestion, '960x960')
        smaller = self.submit('suggestion', self.mixed_runner, request | {'resolution': suggestion})
        self.assertEqual(len(smaller['image_sizes']), 11)

    def test_hd_and_trial_keep_original_bytes_above_aggregate_and_slot_recommendations(self):
        area = 736 * 1280
        self.api.settings['omni']['image_resource_limits'] = [
            {'resolution': '736x1280', 'prepared_pixels': area * 3, 'conditioning_pixels': area * 3, 'seconds': 350},
        ]
        self.open(mixed=True)
        large, small, exact = solid_png(2200, 2400), solid_png(256, 384), solid_png(720, 1280)
        request = {'prompt': 'A rolling ball', 'first_frame': large, 'last_frame': exact,
                   'reference_images': [small] + [large] * 8, 'aspect_ratio': '9:16'}
        for key, fields, output, render, count in [
            ('trial', {}, '486x864', '480x864', 124),
            ('long', {'resolution': '720x1280', 'duration': 10}, '720x1280', '736x1280', 243),
        ]:
            task = self.submit(key, self.mixed_runner, request | fields)
            self.assertEqual((task['actual_resolution'], task['render_resolution'], task['frames']), (output, render, count))
            self.assertGreater(task['prepared_pixels'], 48_000_000)
            self.assertIsNone(task.get('estimated_seconds'))
            codes = [w['code'] for w in task['warnings']]
            self.assertEqual(codes.count('source_over_pixels'), 9)
            self.assertEqual(codes.count('source_below_hd'), int(key == 'long'))
            self.assertIn('timing_unverified', codes)
            _, stored = self.jobs.store.claim(task['task_id'])
            originals = {'first_png': large, 'last_png': exact,
                         **{f'reference_png_{i}': img for i, img in enumerate(request['reference_images'])}}
            self.assertEqual(stored, {slot: base64.b64decode(img) for slot, img in originals.items()})

    def test_slow_calibration_is_only_an_advisory(self):
        self.api.settings['omni']['image_resource_limits'] = [
            {'resolution': '736x1280', 'frames': 192, 'prepared_pixels': 2_000_000,
             'conditioning_pixels': 3_000_000, 'seconds': 601},
            {'resolution': '1280x736', 'frames': 192, 'prepared_pixels': 2_000_000,
             'conditioning_pixels': 3_000_000, 'seconds': 538},
        ]
        self.open(mixed=True)
        task = self.submit('slow', self.base_runner, self.request | {'resolution': '720x1280', 'duration': 8})
        self.assertEqual((task['frames'], task['estimated_seconds'], task['slow']), (192, 601, True))
        self.assertIn({'code': 'estimated_over_budget', 'advisory_seconds': 600}, task['warnings'])

    def test_reference_images_without_frame_guides(self):
        self.open(mixed=True)
        for count in (1, 3, 9):
            with self.subTest(count=count):
                request = {'prompt': f'Use <Picture {count}>', 'reference_images': (self.images * 3)[:count]}
                accepted = self.submit(f'reference-only-{count}', self.mixed_runner, request)
                self.assertEqual(accepted['state'], 'queued')
                payload, inputs = self.mixed_runner.normalize(request)
                names = {role: f'input/{role}.png' for role in inputs}
                graph = self.mixed_runner.compile_task({'task_id': accepted['task_id'], 'seed': 1}, payload, names)
                self.assertFalse({'1090', '1091', '1100', '1101'} & graph.keys())
                self.assertEqual(graph['126']['inputs']['conditioning'], ['136', 0])
                self.assertEqual(list(inputs), [f'reference_png_{index}' for index in range(count)])
                for index, role in enumerate(inputs):
                    self.assertEqual(inputs[role], base64.b64decode(request['reference_images'][index]))
                    self.assertEqual(graph['136']['inputs'][f'ref_images.ref_image_{index}'], [str(1000 + index), 0])
                    self.assertEqual(graph[str(1000 + index)]['inputs']['image'], names[role])
        self.assert_job_error(400, 'invalid_request', 'no-reference', self.mixed_runner, {'prompt': 'No references'})

    def test_image_profiles_fit_bounds_and_preserve_orientation(self):
        self.api.settings['omni']['image_profiles'] = [
            {'resolution': '1280x720', 'max_images': 3},
            {'resolution': '720x1280', 'max_images': 3},
            {'resolution': '768x768', 'max_images': 3},
        ]
        self.open(mixed=True, limits=dimensions)
        for requested, actual in (('1920x1080', '1280x720'), ('2144x1206', '1280x720'),
                                  ('1206x2144', '720x1280'), ('1500x1500', '768x768'),
                                  ('576x1024', '576x1024'), ('1000x562', '1000x562'),
                                  ('700x700', '700x700'), ('1001x563', '1000x562'), ('40x2', '40x32')):
            with self.subTest(requested=requested):
                accepted = self.submit(requested, self.base_runner, self.request | {'resolution': requested})
                self.assertEqual((accepted['requested_resolution'], accepted['actual_resolution']), (requested, actual))
                self.assertEqual(accepted['warnings'], [] if requested == actual else [
                    {'code': 'resolution_adjusted', 'from': requested, 'to': actual},
                ])
        bounded = self.submit('extra-images', self.mixed_runner, self.mixed | {'resolution': '1280x720'})
        self.assertEqual(bounded['actual_resolution'], '832x468')
        self.assertEqual(bounded['warnings'][0]['code'], 'resolution_adjusted')
        for resolution, delivery, render in (
            ('1280x720', (1280, 720), (1280, 704)), ('720x1280', (720, 1280), (704, 1280)),
            ('1000x562', (1000, 562), (992, 544)),
        ):
            with self.subTest(resolution=resolution):
                graph = compiler.compile_graph(str(uuid4()), '<Picture 1>', 3, 'first.png', None, resolution=resolution)
                self.assertEqual(tuple(graph['136']['inputs'][axis] for axis in ('width', 'height')), render)
                self.assertEqual(tuple(graph['1160']['inputs'][axis] for axis in ('width', 'height')), delivery)
                self.assertEqual(graph['130']['inputs']['images'], ['1160', 0])

    def test_media_refs_are_opt_in_and_replay_does_not_reinspect(self):
        module = self.multiref_module
        payload = self.media_request()
        with patch.object(module, 'verify_reference_mp4') as inspect:
            self.open(mixed=True, limits=dimensions)
            self.assert_job_error(400, 'invalid_request', 'mixed-av', self.mixed_runner, payload)
            self.open(mixed=True, limits=dimensions, av=True)
            self.assert_job_error(400, 'invalid_request', 'wide-av', self.mixed_runner,
                                  payload | {'resolution': '832x480'})
            inspect.assert_not_called()
            accepted = self.submit('mixed-av', self.mixed_runner, payload)
            self.assertEqual(accepted['state'], 'queued')
            inspect.assert_called_once()
            self.assertEqual(inspect.call_args.args[0], synthetic_mp4)
            inspect.reset_mock()
            inspect.side_effect = reference_media.ReferenceInspectorUnavailable('synthetic unavailable inspector')
            self.open(mixed=True)
            self.assertEqual(accepted, self.submit('mixed-av', self.mixed_runner, payload | {'resolution': '768x448'}))
            changed = payload | {'reference_videos': [base64.b64encode(synthetic_mp4 + b'different').decode('ascii')]}
            self.assert_job_error(409, 'request_conflict', 'mixed-av', self.mixed_runner, changed)
            inspect.assert_not_called()
            self.open(mixed=True, av=True)
            self.assert_job_error(503, 'backend_unavailable', 'unavailable', self.mixed_runner, payload)
            inspect.side_effect = ValueError('synthetic invalid MP4')
            self.assert_job_error(400, 'invalid_request', 'bad-video', self.mixed_runner, payload)
        self.assertEqual(self.jobs.list(20, 2**63-1, None)['items'], [accepted])

    def test_media_form_limits_and_unbound_prompt_references(self):
        from comfy_workflow_api.workflows.h3_omni import inputs

        payload = self.media_request()
        for changes in (
            {'reference_images': self.images[:2]},
            {'reference_videos': payload['reference_videos'] * 2},
            {'reference_audios': None}, {'reference_videos': ['https://example.invalid/reference.mp4']},
            {'reference_audios': ['AAA=']}, {'prompt': '<Audio 2>'}, {'prompt': '<Video 0>'},
            {'reference_audios': []}, {'reference_videos': []},
        ):
            with self.subTest(changes=changes.keys()), self.assertRaises(ValueError):
                inputs.normalize_multiref(payload | changes)
        normalized, files = inputs.normalize_multiref(payload)
        self.assertTrue(normalized['has_video_reference'])
        self.assertTrue(normalized['has_audio_reference'])
        with patch.object(inputs, 'max_input_bytes', sum(map(len, files.values())) - 1):
            with self.assertRaisesRegex(ValueError, 'size limit'):
                inputs.normalize_multiref(payload)
        self.assertEqual(inputs.normalize_multiref(self.mixed), inputs.normalize_multiref(
            self.mixed | {'reference_audios': [], 'reference_videos': []}))
        with self.assertRaisesRegex(ValueError, 'reference image or a reference video'):
            inputs.normalize_multiref({'prompt': '<Audio 1>', 'reference_audios': payload['reference_audios']})
        for refs, expected in (
            ({'reference_images': self.images[:1], 'reference_audios': payload['reference_audios']},
             {'reference_png_0', 'reference_wav'}),
            ({'reference_videos': payload['reference_videos'], 'reference_audios': payload['reference_audios']},
             {'reference_mp4', 'reference_wav'}),
        ):
            _, files = inputs.normalize_multiref({'prompt': 'Follow the references', **refs})
            self.assertEqual(set(files), expected)

    def test_audio_video_and_mixed_graphs_share_the_same_hybrid_path(self):
        task_id = str(uuid4())
        compile_graph = self.multiref_module.compile_graph
        args = (task_id, '<Picture 1>', 7, 'input/first.png', 'input/last.png', ['input/ref.png'])
        base = compile_graph(*args)
        for audio, clip in ((True, False), (False, True), (True, True)):
            with self.subTest(audio=audio, video=clip):
                graph = compile_graph(*args, reference_audio='input/voice.wav' if audio else None,
                                      reference_video='input/motion.mp4' if clip else None)
                expected = {}
                if audio:
                    expected['ref_audios.ref_audio_0'] = ['1130', 0]
                    self.assertEqual(graph.pop('1130'), {'class_type': 'LoadAudio',
                                                        'inputs': {'audio': 'input/voice.wav'}})
                if clip:
                    expected['ref_videos.ref_video_0'] = ['1121', 0]
                    self.assertEqual(graph.pop('1120'), {'class_type': 'LoadVideo',
                                                        'inputs': {'file': 'input/motion.mp4'}})
                    self.assertEqual(graph.pop('1121'), {'class_type': 'GetVideoComponents',
                                                        'inputs': {'video': ['1120', 0]}})
                self.assertEqual({key: graph['136']['inputs'].pop(key) for key in expected}, expected)
                self.assertEqual(base, graph)
        with self.assertRaises(ValueError):
            compile_graph(*args, reference_video='../motion.mp4')
        graph = compile_graph(task_id, '<Video 1> <Audio 1>', 7, None, None, [], reference_video='input/motion.mp4',
                              reference_audio='input/voice.wav')
        self.assertFalse({'1000', '1090', '1091', '1100', '1101'} & graph.keys())
        self.assertNotIn('ref_images.ref_image_0', graph['136']['inputs'])
        self.assertEqual(graph['136']['inputs']['ref_videos.ref_video_0'], ['1121', 0])
        self.assertEqual(graph['136']['inputs']['ref_audios.ref_audio_0'], ['1130', 0])
        self.assertEqual(graph['126']['inputs']['conditioning'], ['136', 0])
        with self.assertRaisesRegex(ValueError, 'require 768x448'):
            compile_graph(*args, resolution='784x464', reference_video='input/motion.mp4')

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

    def test_live_check_requires_compatible_video_and_audio_nodes(self):
        def socket(prefix, kind):
            return ['COMFY_AUTOGROW_V3', {'template': {
                'prefix': prefix, 'max': 3, 'input': {'required': {'sample': [kind]}},
            }}]

        comfy_type = 'MiniMaxH3ReferenceToVideo'
        schemas = {
            comfy_type: {'input': {'optional': {
                'ref_videos': socket('ref_video_', 'IMAGE'), 'ref_audios': socket('ref_audio_', 'AUDIO'),
            }}},
            'LoadVideo': {'input': {'required': {'file': [[]]}}, 'output': ['VIDEO']},
            'GetVideoComponents': {'input': {'required': {'video': ['VIDEO']}}, 'output': ['IMAGE', 'AUDIO']},
            'LoadAudio': {'input': {'required': {'audio': [[]]}}, 'output': ['AUDIO']},
        }
        client = Mock()
        client.request.side_effect = lambda url, **kwargs: {url.split('/')[-1]: schemas[url.split('/')[-1]]}
        graph = {
            '136': {'class_type': comfy_type, 'inputs': {'ref_videos.ref_video_0': ['1121', 0],
                                                        'ref_audios.ref_audio_0': ['1130', 0]}},
            '1120': {'class_type': 'LoadVideo', 'inputs': {'file': 'input/motion.mp4'}},
            '1121': {'class_type': 'GetVideoComponents', 'inputs': {'video': ['1120', 0]}},
            '1130': {'class_type': 'LoadAudio', 'inputs': {'audio': 'input/voice.wav'}},
        }
        compiler.check_live(client, graph)
        schemas['GetVideoComponents']['output'][0] = 'AUDIO'
        with self.assertRaisesRegex(ValueError, 'ref_video_0'):
            compiler.check_live(client, graph)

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
        task = self.jobs.status(pending['task_id'])
        self.assertEqual((task['state'], task['error_code']), ('failed', 'workflow_unavailable'))
        self.mixed_runner.start.assert_not_called()
        self.assertEqual(self.jobs.result(done['task_id']), (output, result))
        self.assertEqual(self.submit('done', self.mixed_runner, self.mixed)['state'], 'completed')

    def test_only_current_compiler_version_dispatches(self):
        self.open(mixed=True, limits=dimensions)
        for executor, payload in ((self.base_runner, self.request), (self.mixed_runner, self.mixed)):
            with self.subTest(workflow=executor.workflow):
                task = self.submit(executor.workflow, executor, payload)
                with self.jobs.store.transaction() as db:
                    db.execute("UPDATE jobs SET version='obsolete' WHERE task_id=?", (task['task_id'],))
                executor.start = Mock()
                dispatch_tick(self.image_jobs, self.jobs)
                executor.start.assert_not_called()
                result = self.jobs.status(task['task_id'])
                self.assertEqual((result['state'], result['error_code']), ('failed', 'workflow_version_unavailable'))

    def test_native_request_stages_uploads_and_reconciles_reference_media(self):
        from httpx2 import ASGITransport, AsyncClient
        from starlette.applications import Starlette
        from comfy_workflow_api.gateway.protocols.native_http import routes

        self.api.client = Client()
        self.open(mixed=True, av=True)
        runner = self.mixed_runner
        runner._require_ready = Mock()
        client_id = '00000000-0000-4000-8000-000000000008'
        runner.progress_feed = Mock()
        runner.progress_feed.arm.return_value = client_id
        app = Starlette(routes=routes(self.jobs, lambda: True))
        headers = {'Idempotency-Key': 'media'}

        async def submit():
            async with AsyncClient(transport=ASGITransport(app), base_url='http://test', trust_env=False) as client:
                body = {'workflow': runner.workflow, 'input': self.media_request()}
                first = await client.post('/api/v1/jobs', headers=headers, json=body)
                again = await client.post('/api/v1/jobs', headers=headers, json=body)
                self.assertEqual(first.status_code, 202)
                self.assertEqual(again.json(), first.json())
                status = await client.get('/api/v1/jobs/' + first.json()['task_id'], headers=headers)
                self.assertEqual(status.status_code, 200)
                detail = status.json()['status_detail']
                self.assertEqual(detail['context']['frames'], 124)
                self.assertEqual(detail['queue'], {'scope': 'bridge_gpu', 'ahead': 0})
                self.assertEqual(detail['next_action'], 'poll')
                return first.json()['task_id']

        module = self.runner_module
        with patch.object(self.multiref_module, 'verify_reference_mp4') as inspect:
            task = asyncio.run(submit())
        inspect.assert_called_once()
        with patch.object(module, 'check_live'), patch('subprocess.Popen') as launch:
            dispatch_tick(self.image_jobs, self.jobs)
        launch.assert_called_once()
        child_args = launch.call_args.args[0]
        self.assertEqual(child_args[child_args.index('--progress-client-id') + 1], client_id)
        scope = runner.scope(task)
        graph = read_json(scope/'graph.json')
        receipt = read_json(scope/'receipt.json')
        self.assertTrue(receipt['require_audio'])
        uploaded = {}
        calls = []
        folder = f'{runner.input_namespace}/{task}'

        def request(path, method='GET', body=None, content_type=None, **options):
            if path == '/upload/image':
                message = BytesParser(policy=policy.default).parsebytes(
                    f'Content-Type: {content_type}\r\n\r\n'.encode() + body)
                fields = {part.get_param('name', header='Content-Disposition'): part for part in message.iter_parts()}
                file = fields['image']
                name = file.get_filename()
                data = file.get_payload(decode=True)
                self.assertEqual(method, 'POST')
                self.assertEqual(fields['subfolder'].get_payload(), folder)
                self.assertEqual(fields['overwrite'].get_payload(), 'false')
                self.assertEqual(name, sha256(data).hexdigest() + Path(name).suffix)
                self.assertNotIn(name, uploaded)
                uploaded[name] = (file.get_content_type(), data)
                return {'subfolder': folder, 'name': name}
            if path.startswith('/view?'):
                name = parse_qs(urlsplit(path).query)['filename'][0]
                return uploaded[name][1]
            if path == '/prompt':
                self.assertEqual(body['prompt'], graph)
                self.assertEqual(body['client_id'], client_id)
                self.assertEqual(body['prompt_id'], task)
                self.assertEqual(read_json(scope/'receipt.json')['state'], 'dispatching')
                calls.append(task)
                raise TimeoutError('synthetic lost acknowledgment')
            if path == '/history/' + task:
                return {task: {'status': {'status_str': 'success', 'completed': True}, 'outputs': {'92': {'videos': [
                    {'type': 'output', 'subfolder': f'{module.output_namespace}/{task}', 'filename': 'clip_00001.mp4'},
                ]}}}}
            raise AssertionError(path)

        with (
            patch.object(runner.client, 'request', side_effect=request),
            patch('comfy_workflow_api.operations.hardware.task_resources.write_json',
                  side_effect=PermissionError('synthetic write failure')),
            self.assertLogs('comfy_workflow_api.operations.hardware.task_resources', level='WARNING'),
        ):
            self.api.runtime.submitting.side_effect = lambda *args: nullcontext('fixture-instance')
            runner.worker(task, progress_client_id=client_id)
        self.assertEqual(calls, [task])
        self.assertFalse((scope / 'resources.json').exists())
        self.api.runtime.ticket.assert_any_call(task, remove=True)
        self.assertEqual(set(receipt['inputs']), set(uploaded))
        self.assertEqual(sorted(kind for kind, _ in uploaded.values()), ['audio/wav', 'image/png', 'image/png', 'video/mp4'])
        receipt = runner.status(task)
        self.assertEqual(receipt['state'], 'collecting')
        with patch.object(runner.client, 'request', return_value=synthetic_mp4), \
                patch.object(video_runner, 'verify_mp4') as verify:
            self.assertEqual(runner.result(task, receipt)['sha256'], sha256(synthetic_mp4).hexdigest())
        self.assertTrue(verify.call_args.kwargs['require_audio'])

    def test_staged_receipt_and_rejected_submission(self):
        self.open(mixed=True, limits=dimensions)
        executor = self.mixed_runner
        executor._require_ready = Mock()
        task = self.submit('stage', executor, self.mixed | {'resolution': '832x480'})
        task_id = task['task_id']
        mod = self.runner_module
        with patch.object(mod, 'check_live'), patch('subprocess.Popen') as launch:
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
        self.assertEqual(receipt['template_version'], executor.version)
        executor.worker(task_id)
        self.assertEqual(executor.client.upload.call_count, 3)
        self.assertEqual(executor.status(task_id)['error_code'], 'prompt_rejected')
        dispatch_tick(self.image_jobs, self.jobs)
        self.assertEqual(self.jobs.status(task_id)['state'], 'failed')

    def test_http_uses_the_verified_grid_and_reports_adjustments(self):
        from httpx2 import ASGITransport, AsyncClient
        from starlette.applications import Starlette
        from comfy_workflow_api.gateway.protocols.native_http import routes

        self.api.settings['omni']['max_total_image_pixels'] = 64
        self.open(mixed=True, limits=dimensions)
        app = Starlette(routes=routes(self.jobs, lambda: True))

        async def check_http():
            async with AsyncClient(transport=ASGITransport(app), base_url='http://test', trust_env=False) as client:
                for executor, payload in ((self.base_runner, self.request), (self.mixed_runner, self.mixed)):
                    headers = {'Idempotency-Key': executor.workflow}
                    adjusted = await client.post('/api/v1/jobs', headers=headers | {'Idempotency-Key': executor.workflow + '-adjust'}, json={
                        'workflow': executor.workflow, 'input': payload | {'resolution': '800x512'},
                    })
                    self.assertEqual(adjusted.status_code, 202)
                    self.assertEqual(adjusted.json()['actual_resolution'], '768x480')
                    self.assertEqual(adjusted.json()['warnings'][0]['code'], 'resolution_adjusted')
                    accepted = await client.post('/api/v1/jobs', headers=headers, json={
                        'workflow': executor.workflow, 'input': payload | {'resolution': '800×448'},
                    })
                    self.assertEqual(accepted.status_code, 202)
                    self.assertEqual(accepted.json()['workflow'], executor.workflow)
                oversized = await client.post('/api/v1/jobs', headers=headers | {'Idempotency-Key': 'pixel-over'}, json={
                    'workflow': self.mixed_runner.workflow, 'input': self.mixed | {'reference_images': self.images},
                })
                self.assertEqual(oversized.status_code, 202)
                self.assertEqual([warning['to'] for warning in oversized.json()['warnings']], ['3x3'] * 5)

        asyncio.run(check_http())

    def test_receipt_dimensions_reach_mp4_validation(self):
        executor = self.base_runner
        executor.client.request.return_value = b'\0\0\0\x18ftypfixture'
        with patch('comfy_workflow_api.settings.service_paths', return_value=(self.api.root, None, None)), \
                patch.object(video_runner, 'verify_mp4') as verify:
            for width, height in ((768, 448), (800, 448)):
                task_id = str(uuid4())
                executor.scope(task_id).mkdir()
                executor.result(task_id, {'filename': 'clip_001.mp4', 'width': width, 'height': height,
                                          'require_audio': False})
                self.assertEqual(verify.call_args.args[2:], (width, height))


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

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires local ffmpeg and ffprobe')
    def test_media_reference_result_requires_decodable_stereo(self):
        with TemporaryDirectory() as directory:
            silent = Path(directory)/'silent.mp4'
            stereo = Path(directory)/'stereo.mp4'
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi',
                            '-i', 'color=c=blue:s=768x448:r=24', '-frames:v', '124',
                            '-c:v', 'mpeg4', '-threads', '1', str(silent)], check=True, timeout=20)
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(silent), '-f', 'lavfi',
                            '-i', 'anullsrc=channel_layout=stereo:sample_rate=32000',
                            '-shortest', '-c:v', 'copy', '-c:a', 'aac', str(stereo)], check=True, timeout=20)
            video.verify_mp4(silent, sys.executable)
            with self.assertRaisesRegex(ValueError, '32 kHz stereo'):
                video.verify_mp4(silent, sys.executable, require_audio=True)
            video.verify_mp4(stereo, sys.executable, require_audio=True)

    def test_pyav_receives_dimensions_and_reports_invalid_usage(self):
        path = Path('synthetic.mp4')
        with patch.object(video.subprocess, 'check_output', side_effect=FileNotFoundError), \
                patch.object(video.subprocess, 'run', return_value=Mock(returncode=0)) as run:
            video.verify_mp4(path, sys.executable, 800, 448)
            self.assertEqual(run.call_args.args[0][-4:], ['--inspect-mp4', path, '800', '448'])
            run.return_value.returncode = 2
            with self.assertRaises(ValueError):
                video.verify_mp4(path, sys.executable, 800, 448)


class OmniReferenceMediaTests(unittest.TestCase):
    def test_validates_wav_pcm_and_sample_duration(self):
        reference_media.verify_reference_wav(synthetic_wav())
        reference_media.verify_reference_wav(synthetic_wav(channels=2, count=134400))
        for options in ({'rate': 44100}, {'width': 1}, {'channels': 3}, {'count': 63999}, {'count': 134401}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                reference_media.verify_reference_wav(synthetic_wav(**options))
        with self.assertRaises(ValueError):
            reference_media.verify_reference_wav(synthetic_wav()[:-1])

    def test_video_inspection_uses_host_pyav_and_reports_failures(self):
        with patch.object(reference_media.subprocess, 'run') as child:
            with self.assertRaises(ValueError):
                reference_media.verify_reference_mp4(b'synthetic broken bytes', sys.executable)
            child.assert_not_called()
            child.return_value.returncode = 0
            reference_media.verify_reference_mp4(synthetic_mp4, sys.executable)
            self.assertEqual(child.call_args.args[0][:3], [sys.executable, '-I', '-B'])
            self.assertEqual(child.call_args.args[0][-1], '--inspect-reference-mp4')
            self.assertEqual(child.call_args.kwargs['input'], synthetic_mp4)
            child.return_value.returncode = 65
            with self.assertRaisesRegex(ValueError, 'silent H.264'):
                reference_media.verify_reference_mp4(synthetic_mp4, sys.executable)
            child.return_value.returncode = 69
            with self.assertRaises(reference_media.ReferenceInspectorUnavailable):
                reference_media.verify_reference_mp4(synthetic_mp4, sys.executable)
            child.side_effect = subprocess.TimeoutExpired('synthetic inspector', 8)
            with self.assertRaisesRegex(ValueError, 'deadline'):
                reference_media.verify_reference_mp4(synthetic_mp4, sys.executable)
