import json
from pathlib import Path
import shutil
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from comfy_workflow_api import WorkflowAPI
from comfy_workflow_api.workflows.image_jobs.service import ImageJobError, ImageJobs
from comfy_workflow_api.workflows import h3_image
from comfy_workflow_api.workflows.h3_image import backend
from support.fixtures import FakeComfyUI, ROBOT, ROOT, grayscale_png


class H3ComfyUI(FakeComfyUI):
    def __init__(self):
        super().__init__()
        graph, _ = backend.read_snapshot()
        self.loaders = {graph[key]['class_type']: {k: [[v]] for k, v in graph[key]['inputs'].items()}
                        for key in ('model', 'clip', 'vae')}
        self.slots = 9

    def request(self, path, *args, **kwargs):
        if path.startswith('/object_info/'):
            kind = path.split('/')[-1]
            if kind == 'MiniMaxH3ImageConditioning':
                template = {'prefix': 'image_', 'min': 0, 'max': self.slots}
                fields = {'optional': {'images': ['AUTOGROW', {'template': template}], 'vae': ['VAE']}}
            else:
                fields = {'required': self.loaders[kind]}
            return {kind: {'input': fields}}
        return super().request(path, *args, **kwargs)


class H3ImageTest(unittest.TestCase):
    def candidate(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(ROOT / 'config', root / 'config')
        api = WorkflowAPI(root, client=H3ComfyUI())
        config = tomllib.loads((ROOT / 'windows/h3-image.toml').read_text())
        h3_image.configure(config)
        api.settings.update(config)
        api.settings['poll_interval'] = 0
        return ImageJobs(api, readiness=lambda: True)

    def test_candidate_orders_zero_through_nine_and_recovers_dispatched_job(self):
        jobs = self.candidate()
        api, client = jobs.api, jobs.api.client
        images = [grayscale_png(n, n) for n in range(32, 41)]
        for count in range(10):
            with self.subTest(count=count):
                refs = images[:count]
                if count == 8:
                    refs[-1] = refs[0]
                ident = str(uuid4())
                prompt = f'Use <Picture {count}>' if count else 'Draw a circle'
                fields = dict(prompt=prompt, model=h3_image.MODEL, images=refs, seed=str(2**64-1),
                              size='320x256')
                jobs.submit(ident, **fields)
                if count == 9:
                    with self.assertRaises(ImageJobError) as conflict:
                        jobs.submit(ident, **{**fields, 'images': refs[::-1]})
                    self.assertEqual(conflict.exception.code, 'request_conflict')
                self.assertTrue(jobs.dispatch_next())
                graph = client.posts[-1]['prompt']
                inputs = graph['encode']['inputs']
                self.assertEqual(inputs['prompt'], prompt)
                self.assertEqual(client.uploads, refs)
                client.uploads.clear()
                self.assertEqual({k: v for k, v in inputs.items() if k.startswith('images.')},
                                 {f'images.image_{i}': [f'ref_{i}', 0] for i in range(1, count+1)})
                for i in range(1, count+1):
                    self.assertTrue(graph[f'ref_{i}']['inputs']['image'].endswith(f'/{i}.png'))
                self.assertEqual(graph['sample']['inputs']['seed'], 2**64-1)
                client.complete()
                if count == 9:
                    # Reopen both the SDK run and the SQLite queue before collecting the PNG.
                    reopened = WorkflowAPI(api.root, client=client)
                    reopened.settings.update(api.settings)
                    api = reopened
                    jobs = ImageJobs(api, readiness=lambda: True)
                self.assertTrue(jobs.observe_next())
                metadata, png = jobs.result(ident)
                self.assertEqual(png, ROBOT)
                self.assertEqual(metadata['sampling_config']['seed'], fields['seed'])
                self.assertEqual(jobs.submit(ident, **fields)['state'], 'completed')
        self.assertEqual(len(client.posts), 10)
        api.settings['h3_image']['enabled'] = False
        self.assertNotIn(h3_image.MODEL, jobs.models)
        with self.assertRaises(ImageJobError) as disabled:
            jobs.submit(str(uuid4()), **fields)
        self.assertEqual(disabled.exception.code, 'model_not_found')
        self.assertEqual(jobs.result(ident), (metadata, png))

    def test_candidate_rejects_before_admission_and_accepts_exact_budget(self):
        jobs = self.candidate()
        images = [grayscale_png(256, 256)] * 9
        for refs, size, error in (
            (images + images[:1], '1024x1024', '10 references, limit 9'),
            (images, '1408x2048', '1408x2048.*21757952 pixels, limit 21692416'),
            (images[:1] + [grayscale_png(8192, 1)], '1024x1024', 'reference 2 encodes to .*limit 4194304'),
        ):
            ident = str(uuid4())
            with self.assertRaisesRegex(ImageJobError, error):
                jobs.submit(ident, 'Shapes', model=h3_image.MODEL, images=refs, size=size)
            self.assertIsNone(jobs.store.find(ident))
        self.assertFalse(jobs.dispatch_next())
        self.assertEqual((jobs.api.client.uploads, jobs.api.client.posts), ([], []))
        jobs.submit(str(uuid4()), 'Shapes', model=h3_image.MODEL, images=images, size='1376x2048')
        self.assertTrue(jobs.dispatch_next())
        inputs = jobs.api.client.posts[0]['prompt']['encode']['inputs']
        self.assertEqual((inputs['width'], inputs['height']), (1376, 2048))

    def test_missing_vae_weight_or_ninth_slot_stops_before_upload(self):
        for missing in ('vae', 'slot'):
            with self.subTest(missing=missing):
                jobs = self.candidate()
                client = jobs.api.client
                if missing == 'vae':
                    client.loaders['VAELoader']['vae_name'] = [[]]
                else:
                    client.slots = 8
                ident = str(uuid4())
                jobs.submit(ident, 'Shapes', model=h3_image.MODEL, images=[grayscale_png(64, 64)]*9)
                jobs.dispatch_next()
                self.assertEqual(jobs.status(ident)['error_code'], 'h3_image_unavailable')
                self.assertEqual((client.uploads, client.posts), ([], []))

    def test_canvas_and_encoded_budget(self):
        config = dict(h3_image.DEFAULT_LIMITS)
        auto = {'mode': 'follow_image'}
        self.assertEqual(h3_image.canvas(auto, []), (1024, 1024))
        self.assertEqual(h3_image.canvas(auto, [(1365, 2048), (512, 512)]), (1376, 2048))
        self.assertEqual(h3_image.canvas(auto, [(4096, 2730)]), (2048, 1376))
        self.assertEqual(h3_image.canvas({'mode': 'aspect_ratio', 'aspect_ratio': '16:9'}, []), (1376, 768))
        with self.assertRaisesRegex(ValueError, 'reference 1 exceeds'):
            h3_image.check_budget(config, auto, [(0, 0)])
        with self.assertRaisesRegex(ValueError, 'reference 1 encodes to .*limit'):
            h3_image.check_budget(config, auto, [(8192, 1)])
        with self.assertRaisesRegex(ValueError, '3 references, limit 2'):
            h3_image.check_budget(config, auto, [(128, 128)]*3)
        boundary = {'mode': 'explicit', 'width': 2048, 'height': 1024}
        self.assertEqual(h3_image.check_budget(config, boundary, [(2048, 2048)]*2), boundary)
        with self.assertRaisesRegex(ValueError, 'total 4259840 pixels, limit 4000000'):
            h3_image.check_budget(config | {'max_total_pixels': 4_000_000}, auto, [(256, 256)]*2)

    def test_admission_freezes_random_seed_and_replays_after_limit_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT/'config', root/'config')
            api = WorkflowAPI(root, client=FakeComfyUI())
            api.settings['h3_image']['enabled'] = True
            jobs = ImageJobs(api, readiness=lambda: True)
            ident = str(uuid4())
            fields = {'prompt': 'Draw shapes', 'model': h3_image.MODEL, 'images': [ROBOT, ROBOT]}
            with patch('comfy_workflow_api.workflows.image_jobs.service.secrets.randbits', return_value=42) as random:
                jobs.submit(ident, **fields)
                self.assertEqual(json.loads(jobs.store.next_job(pending=True)['request'])['seed'], '42')
                api.settings['h3_image']['max_images'] = 1
                replay = ImageJobs(api, readiness=lambda: False).submit(ident, **fields, pose_control=False)
                self.assertEqual(replay['task_id'], ident)
                with self.assertRaisesRegex(ImageJobError, 'minimax-h3-image.*pose_control'):
                    jobs.submit(ident, **fields, pose_control=True)
                random.assert_called_once()
                with self.assertRaisesRegex(ImageJobError, '2 references, limit 1'):
                    jobs.submit(str(uuid4()), **fields)
            self.assertEqual(api.client.posts, [])

    def test_clip_loader_with_weights_but_without_minimax_type(self):
        graph, _ = backend.read_snapshot()
        model, clip = graph['model'], graph['clip']
        model_fields = {k: [[v]] for k, v in model['inputs'].items()}
        clip_fields = {'clip_name': ['COMBO', {'options': [clip['inputs']['clip_name']]}],
                       'type': [['stable_diffusion']], 'device': [['default']]}
        client = Mock()
        client.request.side_effect = [{model['class_type']: {'input': {'required': model_fields}}},
                                      {clip['class_type']: {'input': {'required': clip_fields}}}]
        with self.assertRaisesRegex(backend.H3ImageUnavailable, 'CLIPLoader.*type'):
            backend.check_nodes(client, graph, 1)

    def test_missing_h3_nodes_fail_before_upload_or_submission(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT/'config', root/'config')
            api = WorkflowAPI(root, client=FakeComfyUI())
            api.settings['h3_image']['enabled'] = True
            jobs = ImageJobs(api, readiness=lambda: True)
            ident = str(uuid4())
            jobs.submit(ident, 'Draw shapes', model=h3_image.MODEL, images=[ROBOT])
            with patch.object(api.client, 'request', return_value={}):
                jobs.dispatch_next()
            self.assertEqual(jobs.status(ident)['error_code'], 'h3_image_unavailable')
            self.assertEqual(api.client.uploads, [])
            self.assertEqual(api.client.posts, [])

    def test_text_graph_sampler_and_explicit_edit_seed(self):
        snapshot, _ = backend.read_snapshot()
        self.assertEqual(snapshot['model']['inputs']['unet_name'], 'minimax_h3_image_pruned_int8_convrot.safetensors')
        self.assertEqual(snapshot['clip']['inputs']['clip_name'], 'qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors')
        self.assertEqual(snapshot['clip']['inputs']['type'], 'minimax')
        self.assertEqual(snapshot['vae']['inputs']['vae_name'], 'minimax_h3_image_vae_fp16.safetensors')
        config = {'enabled': True, **h3_image.DEFAULT_LIMITS}
        for preset in ('fast', 'quality'):
            req = backend.prepare({'prompt':'Draw a circle', 'preset':preset, 'seed':10}, config)
            graph = backend.compile_graph(h3_image.MODEL, snapshot, req)
            self.assertEqual(graph['encode']['inputs']['width'], 1024)
            self.assertNotIn('images.image_1', graph['encode']['inputs'])
            self.assertEqual(graph['sample']['inputs']['steps'], 6)
            edit = backend.prepare({'prompt':'Edit <Picture 1>', 'images':[str(ROOT/'examples/robot.png')], 'seed':42}, config)
            self.assertEqual(edit['seed'], 42)
            self.assertEqual(backend.compile_graph(h3_image.MODEL, snapshot, edit)['encode']['inputs']['images.image_1'], ['ref_1', 0])

    def test_sdk_batch_uses_model_seeds_for_text_and_ordered_edits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(ROOT / 'config', root / 'config')
        api = WorkflowAPI(root, client=FakeComfyUI())
        api.settings['h3_image']['enabled'] = True
        api.settings['sleep_guard']['enabled'] = False
        api.settings['retention']['auto_cleanup'] = False
        self.enterContext(patch.object(backend, 'check_nodes'))
        for images, count in (([], 1), (['robot.png', 'palette.png'], 3)):
            request = {'prompt': 'Draw shapes', 'preset': 'quality', 'seed': 21, 'images': images, 'pose_control': False}
            for entry in (api.compile, api.submit, api.submit_batch):
                with self.assertRaisesRegex(ValueError, 'minimax-h3-image.*pose_control') as invalid:
                    entry(h3_image.MODEL, request | {'pose_control': True}, request_dir=ROOT/'examples')
                self.assertEqual(invalid.exception.code, 'invalid_request')
            batch = api.submit_batch(h3_image.MODEL, request, count, request_dir=ROOT / 'examples')
            expected = list(range(21, 21 + count))
            self.assertEqual([child['seed_used'] for child in batch['children']], expected)
            self.assertEqual((batch['seed_used'], batch['seed_policy']), (21, 'provided_or_random'))
            for post, seed in zip(api.client.posts[-count:], expected):
                graph = post['prompt']
                self.assertEqual((graph['sample']['inputs']['seed'], graph['sample']['inputs']['steps']), (seed, 6))
                self.assertEqual(sum(key.startswith('ref_') for key in graph), len(images))
        self.assertEqual(api.client.uploads[:2], [(ROOT/'examples'/name).read_bytes() for name in images])
        self.assertEqual(api.client.uploads, api.client.uploads[:2] * 3)
        with patch.object(backend.secrets, 'randbits', side_effect=[101, 102]) as random:
            batch = api.submit_batch(h3_image.MODEL, {'prompt': 'Two squares', 'preset': 'fast'}, 2)
            self.assertIsNone(batch['seed_used'])
            self.assertEqual([child['seed_used'] for child in batch['children']], [101, 102])
            api.batch_status(batch['task_id'])
            self.assertEqual(random.call_count, 2)
        posted = len(api.client.posts)
        with self.assertRaisesRegex(ValueError, '64-bit range'):
            api.submit_batch(h3_image.MODEL, {'prompt': 'A square', 'seed': 2**64 - 1}, 2)
        self.assertEqual(len(api.client.posts), posted)
        api.client.lost_ack = True
        batch = api.submit_batch(h3_image.MODEL, {'prompt': 'Three squares', 'seed': 16}, 3)
        self.assertEqual(len(batch['children']), 1)
        self.assertEqual(api.batch_status(batch['task_id'])['children'][0]['seed_used'], 16)
        self.assertTrue(batch['submission_stopped'])
        self.assertEqual(len(api.client.posts), posted + 1)
