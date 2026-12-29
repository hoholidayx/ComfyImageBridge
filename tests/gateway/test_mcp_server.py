import asyncio
import base64
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path

from support.fixtures import FakeComfyUI, PALETTE, ROBOT, ROOT, grayscale_png
import shutil
import tempfile
import tomllib
from threading import Event, current_thread
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4


MCP_INSTALLED = find_spec('mcp') is not None
if MCP_INSTALLED:
    from httpx2 import ASGITransport, AsyncClient
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from PIL import Image
    from comfy_workflow_api import WorkflowAPI
    from comfy_workflow_api.backend import GenerationRuntime
    from comfy_workflow_api.gateway.protocols.mcp import create_mcp_app
    from comfy_workflow_api.workflows.image_jobs.service import ImageJobError, ImageJobs
    from comfy_workflow_api.gateway.protocols.mcp import MAX_HTTP_BODY
    from comfy_workflow_api.gateway.app import create_app
    from comfy_workflow_api.gateway.worker import run_worker
    from comfy_workflow_api.workflows.h3_image import MODEL as H3_IMAGE


def png_bytes(color):
    output = BytesIO()
    with Image.new('RGB', (4, 4), color) as image:
        image.save(output, format='PNG')
    return output.getvalue()


class FakeImageJobs:
    models = ('chatr-omni', 'qwen-image-2.1')
    max_images = 10

    def default_preset(self, model):
        return {'chatr-omni': 'fast', 'qwen-image-2.1': 'quality'}[model]

    def __init__(self):
        self.received = []
        self.received_pose = []
        self.error = None
        self.png = png_bytes('orange')
        self.state = 'completed'

    def run(self, stop):
        stop.wait()

    def submit(self, request_id, prompt, preset, size, seed, images, *, model, pose_control=False):
        if self.error:
            raise self.error
        self.received.append((request_id, prompt, preset, size, seed, images))
        self.received_pose.append(pose_control)
        return {'task_id': request_id, 'state': 'queued'}

    def status(self, task_id):
        completed = self.state == 'completed'
        return {'task_id': task_id, 'state': self.state, 'status_detail': {
            'phase': 'ready' if completed else self.state, 'reason_code': None,
            'observed_at': None, 'freshness': 'final' if completed else 'unknown',
            'timing': {'queued_seconds': None, 'running_seconds': None, 'elapsed_seconds': None},
            'progress': None, 'queue': None, 'eta': {'phase': None, 'task': None}, 'context': {'kind': 'image'},
            'next_action': 'fetch_result' if completed else 'poll', 'poll_after_seconds': None if completed else 2}}

    def result(self, task_id):
        return ({'task_id': task_id, 'width': 4, 'height': 4, 'sha256': hashlib.sha256(self.png).hexdigest(),
                 'seed_used': '18446744073709551615'}, self.png)


@unittest.skipUnless(MCP_INSTALLED, 'requires the optional mcp extra')
class MCPTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.jobs = FakeImageJobs()
        self.enterContext(patch('comfy_workflow_api.gateway.protocols.mcp._POLL_SECONDS', 0.01))
        self.base = 'http://127.0.0.1:8787'
        self.app = create_app(self.jobs, host='127.0.0.1', port=8787)
        started, stopped = asyncio.Event(), asyncio.Event()

        async def lifespan():
            async with self.app.router.lifespan_context(self.app):
                started.set()
                await stopped.wait()

        task = asyncio.create_task(lifespan())

        async def close():
            stopped.set()
            await task

        self.addAsyncCleanup(close)
        await asyncio.wait_for(started.wait(), 5)
        self.http = await self.enterAsyncContext(
            AsyncClient(transport=ASGITransport(self.app), base_url=self.base, trust_env=False),
        )

    def client(self):
        return Client(streamable_http_client(f'{self.base}/mcp', http_client=self.http))

    async def test_tool_discovery_ordered_references_and_reconnect(self):
        request_id = str(uuid4())
        references = (png_bytes('red'), png_bytes('blue'))
        async with self.client() as client:
            self.assertIn('Qwen UNI', client.instructions or '')
            self.assertIn('image_generate', client.instructions or '')
            self.assertNotIn('video_submit', client.instructions or '')
            pose_instruction = 'Set pose_control to true to explicitly request PoseStudio.'
            depth_instruction = 'Bridge does not detect depth maps or infer pose intent from the number of references.'
            self.assertIn(pose_instruction, client.instructions or '')
            self.assertIn(depth_instruction, client.instructions or '')
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertEqual(set(tools), {'image_submit', 'image_status', 'image_result', 'image_generate'})
            for name in ('image_submit', 'image_generate'):
                tool = tools[name]
                self.assertIn(pose_instruction, tool.description)
                self.assertIn(depth_instruction, tool.description)
                self.assertIn('ChatR Omni v0.2 with exactly two references', tool.description)
                self.assertNotIn('pose_control', tool.input_schema['required'])
                pose_property = tool.input_schema['properties']['pose_control']
                self.assertEqual(pose_property['type'], 'boolean')
                self.assertIs(pose_property['default'], False)
                self.assertIn(pose_instruction, pose_property['description'])
                self.assertIn(depth_instruction, pose_property['description'])
                self.assertIn('Other ChatR and Qwen requests ignore the flag.', pose_property['description'])
            submit_schema = tools['image_submit'].input_schema
            self.assertNotIn('H3', json.dumps(submit_schema))
            self.assertIn('divisible by 32', submit_schema['properties']['size']['description'])
            self.assertNotIn('n', submit_schema['properties'])
            self.assertEqual(submit_schema['properties']['model']['enum'], list(self.jobs.models))
            self.assertEqual(submit_schema['properties']['model']['default'], 'chatr-omni')
            self.assertEqual(set(submit_schema['properties']['preset']['enum']), {'fast', 'quality'})
            self.assertNotIn('preset', submit_schema['required'])
            self.assertNotIn('default', submit_schema['properties']['preset'])
            self.assertFalse(submit_schema['additionalProperties'])
            generate_properties = dict(tools['image_generate'].input_schema['properties'])
            wait = generate_properties.pop('wait_timeout_seconds')
            self.assertEqual((wait['minimum'], wait['default'], wait['maximum']), (1, 180, 180))
            self.assertEqual(generate_properties, submit_schema['properties'])
            response = await client.call_tool('image_submit', {
                'request_id': request_id, 'prompt': 'Change the colors', 'preset': 'quality', 'size': 'auto',
                'images': [base64.b64encode(png).decode('ascii') for png in references],
            })
            self.assertFalse(response.is_error)
            self.assertEqual(response.structured_content, {'task_id': request_id, 'state': 'queued'})
        self.assertEqual(self.jobs.received, [(request_id, 'Change the colors', 'quality', 'auto', None, references)])
        async with self.client() as client:
            status = await client.call_tool('image_status', {'task_id': request_id})
            self.assertEqual(status.structured_content, self.jobs.status(request_id))
            self.assertEqual(json.loads(status.content[0].text), status.structured_content)
            self.assertIn('status_detail', tools['image_status'].output_schema['required'])
            result = await client.call_tool('image_result', {'task_id': request_id})
            self.assertFalse(result.is_error)
            self.assertEqual(result.structured_content['seed_used'], '18446744073709551615')
            self.assertEqual(len(result.content), 1)
            self.assertEqual(result.content[0].mime_type, 'image/png')
            self.assertEqual(base64.b64decode(result.content[0].data), self.jobs.png)

    async def test_both_tiers_and_omission_reach_queue_without_client_defaults(self):
        async with self.client() as client:
            for name in ('image_generate', 'image_submit'):
                for preset in (None, 'fast', 'quality'):
                    args = {'request_id': str(uuid4()), 'prompt': 'A red circle'}
                    if preset:
                        args['preset'] = preset
                        args['pose_control'] = True
                    response = await client.call_tool(name, args)
                    self.assertFalse(response.is_error)
                    self.assertEqual(self.jobs.received[-1][2], preset)
                    self.assertIs(self.jobs.received_pose[-1], preset is not None)

    async def test_invalid_arguments_and_backend_error_are_structured(self):
        async with self.client() as client:
            arguments = {'request_id': str(uuid4()), 'prompt': 'Geometric shapes'}
            for bad in ({'preset': 'chatr'}, {'n': 4}, {'images': ['%%%']}, {'seed': 42}, {'pose_control': 'true'},
                        {'images': [base64.b64encode(b'not a PNG').decode('ascii')]},
                        {'images': [base64.b64encode(png_bytes('black')[:32]).decode('ascii')]}):
                result = await client.call_tool('image_submit', arguments | bad)
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content['error_code'], 'invalid_request')
                self.assertEqual(result.structured_content['details']['field'], next(iter(bad)))
            invalid = await client.call_tool('image_submit', arguments | {'seed': 42, 'images': ['private-media']})
            self.assertEqual(invalid.structured_content['details']['example'], '42')
            self.assertNotIn('private-media', invalid.content[0].text)
            self.jobs.error = ImageJobError('backend_unavailable', 'ComfyUI is unavailable')
            result = await client.call_tool('image_submit', arguments)
            self.assertTrue(result.is_error)
            self.assertEqual(result.structured_content['error_code'], 'backend_unavailable')
        self.assertEqual(self.jobs.received, [])

    async def test_synchronous_wait_limit_leaves_background_tools_available(self):
        self.jobs.state = 'running'
        first, second, excess, background = (
            {'request_id': str(uuid4()), 'prompt': 'A square'} for _ in range(4)
        )
        async with self.client() as client, asyncio.TaskGroup() as tasks:
            one = tasks.create_task(client.call_tool('image_generate', first))
            two = tasks.create_task(client.call_tool('image_generate', second))
            async with asyncio.timeout(2):
                while len(self.jobs.received) < 2:
                    await asyncio.sleep(0.01)
            busy = await client.call_tool('image_generate', excess)
            self.assertTrue(busy.is_error)
            self.assertEqual(busy.structured_content['error_code'], 'image_concurrency_limited')
            submitted = await client.call_tool('image_submit', background)
            self.assertEqual(submitted.structured_content['state'], 'queued')
            status = await client.call_tool('image_status', {'task_id': first['request_id']})
            self.assertEqual(status.structured_content['state'], 'running')
            self.jobs.state = 'completed'
        self.assertFalse(one.result().is_error)
        self.assertFalse(two.result().is_error)
        self.assertEqual(len(self.jobs.received), 3)

    async def test_image_routes_are_mcp_only_with_native_video_enabled(self):
        video = Mock(video_models=None)
        video.list.return_value = {"tasks": []}
        app = create_app(self.jobs, host='127.0.0.1', port=8787, native_jobs=video)
        async with AsyncClient(transport=ASGITransport(app), base_url=self.base) as http:
            self.assertEqual((await http.get('/v1/models')).status_code, 404)
            for path in ('/v1/images/generations', '/v1/images/edits'):
                self.assertEqual((await http.post(path)).status_code, 404)
            self.assertEqual(self.jobs.received, [])
            response = await http.get('/api/v1/jobs')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), video.list.return_value)

    async def test_health_origin_host_and_body_limits(self):
        healthy = await self.http.get('/healthz')
        self.assertEqual(healthy.status_code, 200)
        self.assertEqual(healthy.json()['service'], 'comfy-image-mcp')
        self.assertEqual((await self.http.get('/healthz', headers={'Host': 'untrusted.test'})).status_code, 421)
        self.assertEqual((await self.http.get('/healthz', headers={'Origin': 'null'})).status_code, 403)
        self.assertEqual((await self.http.post('/mcp', json={}, headers={'Origin': 'http://untrusted.test'})).status_code, 403)
        self.assertEqual((await self.http.post('/mcp', headers={'Content-Length': str(MAX_HTTP_BODY + 1)})).status_code,
                         413)

    async def test_body_limit_also_applies_without_content_length(self):
        with patch('comfy_workflow_api.gateway.protocols.mcp.MAX_HTTP_BODY', 128):
            app = create_app(self.jobs, host='127.0.0.1', port=8787)

        async def body():
            yield b' ' * 100
            yield b' ' * 100

        async with AsyncClient(transport=ASGITransport(app), base_url=self.base, trust_env=False) as client:
            response = await client.post('/mcp', content=body(), headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status_code, 413)

    async def test_generate_wait_bounds_and_default(self):
        async with self.client() as client:
            for seconds in (None, 180, 121):
                args = {'request_id': str(uuid4()), 'prompt': 'A square'}
                if seconds is not None:
                    args['wait_timeout_seconds'] = seconds
                with patch('comfy_workflow_api.gateway.protocols.mcp.asyncio.timeout',
                           wraps=asyncio.timeout) as timeout:
                    result = await client.call_tool('image_generate', args)
                    self.assertFalse(result.is_error)
                    timeout.assert_any_call(seconds or 180)
            for seconds in (0, 181):
                args = {'request_id': str(uuid4()), 'prompt': 'A square', 'wait_timeout_seconds': seconds}
                self.assertTrue((await client.call_tool('image_generate', args)).is_error)
            self.assertEqual(len(self.jobs.received), 3)


@unittest.skipUnless(MCP_INSTALLED, 'requires the optional mcp extra')
class ManagedAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_h3_fast_replay_with_same_parameters(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(ROOT/'config', root/'config')
        backend = FakeComfyUI()
        response_png = grayscale_png(64, 96)
        original_request = backend.request

        def fake_request(path, *args, **kwargs):
            return response_png if path.startswith('/view?') else original_request(path, *args, **kwargs)

        self.enterContext(patch.object(backend, 'request', side_effect=fake_request))
        self.enterContext(patch('comfy_workflow_api.workflows.h3_image.backend.check_nodes'))
        random = self.enterContext(patch('comfy_workflow_api.workflows.image_jobs.service.secrets'))
        random.randbits.side_effect = (71, 72, 73)

        api = WorkflowAPI(root, client=backend)
        api.settings.update(tomllib.loads((ROOT / 'windows/h3-image.toml').read_text()))
        api.settings['poll_interval'] = 0
        api.settings['retention']['max_tasks'] = 1
        jobs = ImageJobs(api, readiness=lambda: True)
        app = create_mcp_app(jobs, name='h3-replay', worker_ready=lambda: True,
                             hosts=['127.0.0.1:*'], origins=[])
        base = 'http://127.0.0.1:8787'
        common = {'model': H3_IMAGE, 'prompt': 'Draw a blue circle', 'size': '64x96'}
        text = {**common, 'preset': 'fast', 'request_id': str(uuid4())}
        references = [grayscale_png(n, n) for n in range(32, 41)]
        edit = {**common, 'preset': 'fast', 'request_id': str(uuid4()),
                'images': [base64.b64encode(png).decode('ascii') for png in references]}
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app), base_url=base) as http:
            async with Client(streamable_http_client(f'{base}/mcp', http_client=http)) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                self.assertIn(H3_IMAGE, client.instructions)
                for name in ('image_submit', 'image_generate'):
                    props = tools[name].input_schema['properties']
                    self.assertEqual(props['model']['enum'], ['chatr-omni', 'qwen-image-2.1', H3_IMAGE])
                    self.assertEqual(props['model']['default'], 'chatr-omni')
                    self.assertEqual(props['images']['maxItems'], 10)
                    self.assertIn('up to 9', tools[name].description)
                    for detail in ('<Picture N>', '4194304', '21692416'):
                        self.assertIn(detail, props['images']['description'])
                    self.assertIn('6 steps', props['preset']['description'])
                    self.assertIn('rejects pose_control=true', props['pose_control']['description'])
                    pose = await client.call_tool(name, edit | {'pose_control': True})
                    self.assertTrue(pose.is_error)
                    self.assertEqual(pose.structured_content['error_code'], 'invalid_request')
                    self.assertEqual(pose.structured_content['details']['field'], 'pose_control')
                    self.assertIn(H3_IMAGE, pose.structured_content['message'])
                excess = await client.call_tool('image_submit', edit | {'images': edit['images'] + edit['images'][:1]})
                self.assertIn('10 references, limit 9', excess.structured_content['message'])
                self.assertIsNone(jobs.store.find(edit['request_id']))
                rejected = await client.call_tool('image_submit', text | {'preset': 'chatr'})
                self.assertTrue(rejected.is_error)
                self.assertEqual(rejected.structured_content['error_code'], 'invalid_request')
                size = await client.call_tool('image_submit', text | {'size': '700x700'})
                self.assertEqual(size.structured_content['details']['field'], 'size')
                self.assertIn('divisible by 32', size.structured_content['message'])
                for submitted, seed in ((text, 71), (edit, 72)):
                    task_id = submitted['request_id']
                    executions = len(backend.posts) + 1
                    expected = {'task_id': task_id, 'state': 'pending'}
                    initial = await client.call_tool('image_submit', submitted)
                    self.assertEqual(initial.structured_content, expected)
                    status = await client.call_tool('image_status', {'task_id': task_id})
                    context = status.structured_content['status_detail']['context']
                    self.assertEqual(context['model'], H3_IMAGE)
                    self.assertEqual(context['reference_count'], len(submitted.get('images', [])))
                    replay = await client.call_tool('image_submit', submitted)
                    self.assertEqual(replay.structured_content, expected)

                    changes = [{'preset': 'quality'}, {'model': 'qwen-image-2.1'},
                               {'prompt': 'Draw a red triangle'}, {'size': '96x64'}, {'seed': '93'}]
                    if 'images' in submitted:
                        changes.append({'images': submitted['images'][::-1]})
                    for change in changes:
                        with self.subTest(change=next(iter(change))):
                            conflict = await client.call_tool('image_submit', submitted | change)
                            self.assertTrue(conflict.is_error)
                            self.assertEqual(conflict.structured_content['error_code'], 'request_conflict')

                    self.assertTrue(jobs.dispatch_next())
                    graph = backend.posts[-1]['prompt']
                    self.assertEqual(graph['sample']['inputs']['seed'], seed)
                    backend.complete()
                    self.assertTrue(jobs.observe_next())
                    generated = await client.call_tool('image_generate', submitted)
                    self.assertFalse(generated.is_error, generated.structured_content)
                    self.assertEqual(generated.structured_content['task_id'], task_id)
                    self.assertEqual(generated.structured_content['seed_used'], str(seed))
                    self.assertEqual(generated.structured_content['model'], H3_IMAGE)
                    self.assertEqual(generated.structured_content['sampling_config'], {
                        'preset': 'native', 'sampler_class': 'KSampler', 'sampler_name': 'euler',
                        'scheduler': 'simple', 'steps': 6, 'cfg': 1, 'denoise': 1, 'use_lora': False,
                        'seed': str(seed)})
                    fetched = await client.call_tool('image_result', {'task_id': task_id})
                    self.assertEqual(fetched.structured_content, generated.structured_content)
                    self.assertEqual(base64.b64decode(generated.content[0].data), response_png)
                    self.assertFalse(jobs.dispatch_next())
                    self.assertEqual(len(backend.posts), executions)
                    self.assertEqual(random.randbits.call_count, executions)

                expired = await client.call_tool('image_submit', text)
                self.assertEqual(expired.structured_content, {'task_id': text['request_id'], 'state': 'expired',
                                                              'error_code': 'result_expired'})
                result = await client.call_tool('image_generate', text)
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content['error_code'], 'result_expired')
                self.assertEqual(random.randbits.call_count, 2)

                fresh = await client.call_tool('image_submit', common | {'request_id': str(uuid4())})
                self.assertEqual(fresh.structured_content['state'], 'pending')
                saved = json.loads(jobs.store.next_job(pending=True)['request'])
                self.assertEqual((saved['preset'], saved['seed']), ('quality', '73'))
                self.assertEqual(backend.uploads, references)
                self.assertEqual(len(backend.posts), 2)

    async def test_qwen_models_dispatch_both_tiers_for_text_and_reference_images(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for directory in ('config', 'workflows'):
            shutil.copytree(ROOT/directory, root/directory)
        settings = root / 'config/settings.toml'
        settings.write_text(settings.read_text().replace('default_model = "chatr-omni"',
                            'default_model = "qwen-image-2.1"\nuni_default_preset = "fast"'))
        backend = FakeComfyUI()
        api = WorkflowAPI(root, client=backend)
        api.settings['poll_interval'] = 0
        jobs = ImageJobs(api, readiness=lambda: True)
        app = create_mcp_app(jobs, name='model-routing', worker_ready=lambda: True,
                             hosts=['127.0.0.1:*'], origins=[])
        base = 'http://127.0.0.1:8787'
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app), base_url=base) as http:
            async with Client(streamable_http_client(f'{base}/mcp', http_client=http)) as client:
                for tool in ('image_submit', 'image_generate'):
                    args = {'request_id': str(uuid4()), 'prompt': 'A blue circle', 'model': 'chatr-omni-90k'}
                    response = await client.call_tool(tool, args)
                    self.assertTrue(response.is_error)
                    self.assertIsNone(jobs.store.find(args['request_id']))
                tools = (await client.list_tools()).tools
                for tool in tools:
                    if tool.name in ('image_submit', 'image_generate'):
                        properties = tool.input_schema['properties']
                        self.assertEqual(properties['model']['default'], 'qwen-image-2.1')
                        self.assertIn('Original UNI fast (default) 6, quality 40.', properties['preset']['description'])
                for variant, model, preset, steps, cfg in (
                        ('90k', 'chatr-omni', 'fast', 8, 1), ('90k', 'chatr-omni', 'quality', 35, 5),
                        ('v0.2', 'chatr-omni', 'fast', 8, 1), ('v0.2', 'chatr-omni', 'quality', 35, 5),
                        ('90k', 'qwen-image-2.1', 'fast', 6, 1), ('90k', 'qwen-image-2.1', 'quality', 40, 1)):
                    api.settings['qwen_image']['chatr_backend'] = variant
                    self.assertEqual((await client.list_tools()).tools, tools)
                    for images in ([], [base64.b64encode(ROBOT).decode('ascii')]):
                        args = {'request_id': str(uuid4()), 'prompt': 'A blue circle', 'model': model,
                                'preset': preset, 'images': images}
                        if model == 'qwen-image-2.1' and preset == 'fast':
                            del args['model'], args['preset']
                        response = await client.call_tool('image_submit', args)
                        self.assertFalse(response.is_error)
                        self.assertTrue(jobs.tick())
                        graph = backend.posts[-1]['prompt']
                        sampler = graph['458']['inputs']
                        self.assertEqual((sampler['steps'], sampler['cfg']), (steps, cfg))
                        if variant == 'v0.2':
                            self.assertIn('omni-v0.2-INT8', graph['451']['inputs']['unet_name'])
                            self.assertEqual('479' in graph, preset == 'fast')
                            self.assertEqual(sampler['sampler_name'], 'er_sde')
                        else:
                            self.assertEqual('step90000' in graph['451']['inputs']['unet_name'], model == 'chatr-omni')
                            self.assertIs(graph['485']['inputs']['switch'], preset == 'fast')
                            self.assertEqual(sampler['sampler_name'], 'euler')
                        if model == 'qwen-image-2.1' and preset == 'fast':
                            self.assertEqual(graph['479']['inputs']['lora_name'], 'p_q_image_2.1_6_steps_v0.2_comfyui_bf16.safetensors')
                        self.assertEqual('input_1' in graph, bool(images))
                        backend.complete()
                        self.assertTrue(jobs.tick())
                        result = await client.call_tool('image_result', {'task_id': args['request_id']})
                        self.assertEqual((result.structured_content['model'], result.structured_content['preset']),
                                         (model, preset))

    async def test_synchronous_timeout_and_edit_reuse_the_durable_async_queue(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for directory in ('config', 'workflows'):
            shutil.copytree(ROOT/directory, root/directory)
        backend = FakeComfyUI()
        runtime = Mock(spec=GenerationRuntime)
        runtime.submitting.side_effect = lambda *_: nullcontext('test-instance')
        runtime.accepting.side_effect = lambda *_: nullcontext()
        runtime.fetching.side_effect = lambda *_: nullcontext()
        runtime.retired.return_value = None
        api = WorkflowAPI(root, client=backend, runtime_factory=lambda _: runtime)
        api.settings['poll_interval'] = 0.01
        api.settings['retention']['auto_cleanup'] = False
        app = create_app(ImageJobs(api), host='127.0.0.1', port=8787)
        base = 'http://127.0.0.1:8787'
        self.enterContext(patch('comfy_workflow_api.gateway.protocols.mcp._POLL_SECONDS', 0.01))

        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app), base_url=base) as http:
            async with Client(streamable_http_client(f'{base}/mcp', http_client=http)) as client:
                original = {'request_id': str(uuid4()), 'prompt': 'A square'}
                task = {'task_id': original['request_id']}
                waited = await client.call_tool('image_generate', {**original, 'wait_timeout_seconds': 1})
                self.assertTrue(waited.is_error)
                self.assertEqual(waited.structured_content['error_code'], 'image_wait_timeout')
                self.assertEqual(waited.structured_content['task_id'], task['task_id'])
                self.assertEqual(waited.structured_content['state'], 'queued')
                self.assertEqual(len(backend.posts), 1)

                self.assertEqual(backend.posts[0]['prompt']['458']['inputs']['steps'], 8)
                self.assertEqual(backend.posts[0]['prompt']['496']['class_type'], 'ModelSamplingFlux')
                backend.complete()
                generated = await client.call_tool('image_generate', {**original, 'wait_timeout_seconds': 2})
                self.assertFalse(generated.is_error)
                self.assertEqual(generated.structured_content, (await client.call_tool('image_result', task)).structured_content)
                self.assertEqual(base64.b64decode(generated.content[0].data), ROBOT)
                self.assertEqual(len(backend.posts), 1)

                edit = {'request_id': str(uuid4()), 'prompt': 'Change the colors', 'preset': 'fast',
                        'images': [base64.b64encode(png).decode('ascii') for png in (ROBOT, PALETTE)]}
                submission = await client.call_tool('image_submit', edit)
                self.assertFalse(submission.is_error)
                async with asyncio.TaskGroup() as tasks:
                    edited = tasks.create_task(client.call_tool('image_generate', {**edit, 'wait_timeout_seconds': 2}))
                    async with asyncio.timeout(2):
                        while len(backend.posts) < 2:
                            await asyncio.sleep(0.01)
                    backend.complete()
                result = edited.result()
                self.assertFalse(result.is_error)
                self.assertEqual(result.structured_content['task_id'], edit['request_id'])
                self.assertEqual((result.structured_content['model'], result.structured_content['preset']),
                                 ('chatr-omni', 'fast'))
                self.assertEqual(result.content[0].mime_type, 'image/png')
                self.assertEqual(base64.b64decode(result.content[0].data), ROBOT)
        self.assertEqual(backend.uploads, [ROBOT, PALETTE])
        self.assertEqual(len(backend.posts), 2)

    async def test_health_and_submission_share_worker_readiness(self):
        jobs = FakeImageJobs()
        base = 'http://127.0.0.1:8787'
        exited = Event()
        worker = None

        def run(_stop):
            nonlocal worker
            worker = current_thread()
            exited.set()

        app = create_app(jobs, host='127.0.0.1', port=8787, run_worker=run)
        async with app.router.lifespan_context(app):
            self.assertTrue(await asyncio.to_thread(exited.wait, 3))
            await asyncio.to_thread(worker.join, 3)
            async with AsyncClient(transport=ASGITransport(app), base_url=base, trust_env=False) as http:
                self.assertEqual((await http.get('/healthz')).status_code, 503)
                async with Client(streamable_http_client(f'{base}/mcp', http_client=http)) as client:
                    task_id = str(uuid4())
                    result = await client.call_tool('image_submit', {'request_id': task_id, 'prompt': 'A square'})
                    self.assertTrue(result.is_error)
                    self.assertEqual(result.structured_content['error_code'], 'worker_unavailable')
                    status = await client.call_tool('image_status', {'task_id': task_id})
                    self.assertEqual(status.structured_content['state'], 'completed')
        self.assertEqual(jobs.received, [])

    async def test_maintenance_runs_under_the_worker_lock_and_exits_on_shutdown(self):
        entered, exited = Event(), Event()

        @contextmanager
        def maintenance(api):
            with (api.data/'image-jobs/worker.lock').open('a') as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            entered.set()
            try:
                yield
            finally:
                exited.set()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copytree(ROOT/'config', root/'config')
            stop = Event()
            with patch('comfy_workflow_api.gateway.worker.automatic_cleanup', maintenance), \
                    patch('comfy_workflow_api.gateway.worker.WorkerControl.record'):
                worker = asyncio.create_task(asyncio.to_thread(run_worker, root, stop))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                    self.assertFalse(exited.is_set())
                finally:
                    stop.set()
                    await worker
            self.assertTrue(exited.is_set())
