"""Exercise the HTTP adapter with the real durable queue and a fake ComfyUI."""
import asyncio
import base64
from contextlib import asynccontextmanager, nullcontext
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from comfy_workflow_api import WorkflowAPI
from comfy_workflow_api.backend import BackendUnavailable, ExternalGpuBusy, GenerationRuntime
from comfy_workflow_api.workflows.image_jobs.service import ImageJobs
from comfy_workflow_api.operations.power.gate import admission_epoch, resume_offset
from comfy_workflow_api.storage import now, write_json
from support.fixtures import FakeComfyUI, ROBOT, ROOT


MCP_INSTALLED = find_spec('mcp') is not None
if MCP_INSTALLED:
    from httpx2 import ASGITransport, AsyncClient
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from PIL import Image
    from comfy_workflow_api.server import create_managed_app


BASE = 'http://127.0.0.1:8787'
MODELS = '/v1/models'
GENERATE = '/v1/images/generations'
EDIT = '/v1/images/edits'
PROMPT = 'Draw a blue square'


def image_bytes(file_format, color):
    with Image.new('RGB', (8, 6), color) as image, BytesIO() as output:
        image.save(output, format=file_format, lossless=True)
        return output.getvalue()


class _Backend(FakeComfyUI):
    finish_on_submit = True

    def request(self, path, method='GET', body=None, **kwargs):
        response = super().request(path, method=method, body=body, **kwargs)
        if path == '/prompt' and self.finish_on_submit:
            self.complete()
        return response

    def finish_all(self):
        self.finish_on_submit = True
        for post in self.posts.copy():
            self.complete(prompt_id=post['prompt_id'])


@unittest.skipUnless(MCP_INSTALLED, 'requires the optional mcp extra')
class OpenAIImagesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        for name in ('config', 'workflows'):
            shutil.copytree(ROOT/name, self.root/name)
        self.backend = _Backend()
        self.runtime = Mock(spec=GenerationRuntime)
        self.runtime.submitting.side_effect = lambda *_: nullcontext('test-instance')
        self.runtime.accepting.side_effect = lambda *_: nullcontext()
        self.runtime.fetching.side_effect = lambda *_: nullcontext()
        self.runtime.retired.return_value = None
        self.api = WorkflowAPI(self.root, client=self.backend, runtime_factory=lambda _: self.runtime)
        self.api.settings['poll_interval'] = 0.01
        self.api.settings['retention']['auto_cleanup'] = False
        self.enterContext(patch('comfy_workflow_api.gateway.protocols.openai_images._POLL_SECONDS', 0.01))

    def app(self, *, enabled=True, wait_timeout=2):
        self.api.settings['openai_images'].update(enabled=enabled, wait_timeout_seconds=wait_timeout)
        with patch('comfy_workflow_api.gateway.bootstrap.WorkflowAPI', return_value=self.api), \
                patch('comfy_workflow_api.gateway.bootstrap.WorkerControl', return_value=None):
            return create_managed_app(self.root, self.backend.base_url, host='127.0.0.1', port=8787)

    @asynccontextmanager
    async def serve(self, *, wait_timeout=2):
        app = self.app(wait_timeout=wait_timeout)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app), base_url=BASE, trust_env=False) as http:
                yield app, http

    async def wait_for_posts(self, count):
        async with asyncio.timeout(2):
            while len(self.backend.posts) < count:
                await asyncio.sleep(0.01)

    def check_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        error = response.json()['error']
        self.assertEqual(set(error), {'code', 'message', 'param', 'type'})
        self.assertEqual(error['code'], code)

    def check_image(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        output = base64.b64decode(response.json()['data'][0]['b64_json'], validate=True)
        with Image.open(BytesIO(output)) as image:
            self.assertEqual(image.format, 'PNG')
            image.load()
        task_id = response.headers['x-request-id']
        metadata, png = ImageJobs(self.api).result(task_id, include_created=True)
        self.assertEqual(response.json()['created'], metadata['created'])
        self.assertEqual(output, png)
        self.assertEqual(output, ROBOT)
        return task_id

    async def test_external_gpu_error_crosses_protocols_and_keeps_dispatched_results(self):
        home = self.api.data / 'bridge-worker'
        worker = {'pid': 12}
        write_json(home / 'state.json', {'phase': 'running', 'process': worker})

        def publish(activity, *prompts):
            write_json(home / 'environment.json', {
                'worker': worker, 'sampled_at': time.monotonic(), 'resume_offset': resume_offset(),
                'epoch': admission_epoch(self.api), 'service_instance_id': None, 'service_phase': None,
                'interval_seconds': 5, 'observed_at': now(), 'gpu': None,
                'external_gpu': {'state': activity}, 'active_prompt_ids': list(prompts),
            })

        self.backend.finish_on_submit = False
        with patch('comfy_workflow_api.operations.environment_monitor.matches', return_value=True):
            async with self.serve() as (_, http), \
                       Client(streamable_http_client(f'{BASE}/mcp', http_client=http)) as mcp, \
                       asyncio.TaskGroup() as tasks:
                publish('busy')
                self.check_error(await http.post(GENERATE, json={'prompt': PROMPT}), 503, ExternalGpuBusy.code)
                blocked = await mcp.call_tool('image_submit', {'request_id': str(uuid4()), 'prompt': PROMPT})
                self.assertTrue(blocked.is_error)
                self.assertEqual(blocked.structured_content['error_code'], ExternalGpuBusy.code)
                self.assertEqual(self.backend.posts, [])

                publish('idle')
                key = {'Idempotency-Key': 'external-after-ack'}
                accepted = tasks.create_task(http.post(GENERATE, json={'prompt': PROMPT}, headers=key))
                await self.wait_for_posts(1)
                publish('busy', self.backend.posts[0]['prompt_id'])
                response = await accepted
                self.check_error(response, 503, ExternalGpuBusy.code)
                ident = response.headers['x-request-id']
                status = (await mcp.call_tool('image_status', {'task_id': ident})).structured_content
                self.assertIn(status['state'], ('submitting', 'queued', 'running'))
                self.assertEqual(status['environment_error']['code'], ExternalGpuBusy.code)
                self.backend.complete()
                publish('idle')
                self.assertEqual(self.check_image(await http.post(GENERATE, json={'prompt': PROMPT}, headers=key)), ident)

                task_id = str(uuid4())
                waiting = tasks.create_task(mcp.call_tool('image_generate', {'request_id': task_id, 'prompt': PROMPT}))
                await self.wait_for_posts(2)
                publish('busy', self.backend.posts[1]['prompt_id'])
                result = await waiting
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured_content['task_id'], task_id)
                self.assertEqual(result.structured_content['error_code'], ExternalGpuBusy.code)
        self.assertEqual(len(self.backend.posts), 2)

    async def test_models_are_opt_in_and_discoverable_without_a_worker(self):
        async with AsyncClient(transport=ASGITransport(self.app(enabled=False)), base_url=BASE) as http:
            self.assertEqual((await http.get(MODELS)).status_code, 404)
            self.assertEqual((await http.post(GENERATE, json={'prompt': PROMPT})).status_code, 404)
            self.assertEqual((await http.post(EDIT)).status_code, 404)
        async with AsyncClient(transport=ASGITransport(self.app()), base_url=BASE) as http:
            models = (await http.get(MODELS)).json()
            self.assertEqual(models['object'], 'list')
            self.assertEqual([(model['id'], model['object']) for model in models['data']], [('chatr-omni-90k', 'model'), ('qwen-image-2.1', 'model')])
            self.assertEqual((await http.get(MODELS, headers={'Host': 'untrusted.test'})).status_code, 421)
            self.assertEqual((await http.get(MODELS, headers={'Origin': 'null'})).status_code, 403)
            self.check_error(await http.post(GENERATE, json={'prompt': PROMPT}), 503, 'worker_unavailable')

    async def test_generation_quality_and_edit_preserve_png_and_reference_order(self):
        png = image_bytes('PNG', 'red')
        jpeg = image_bytes('JPEG', 'green')
        webp = image_bytes('WEBP', 'blue')
        async with self.serve() as (_, http):
            for model, quality, steps, lora in (
                    (None, None, 8, True), (None, 'auto', 8, True), (None, 'medium', 35, False),
                    ('chatr-omni-90k', 'high', 35, False), ('chatr-omni-90k', 'low', 8, True),
                    ('qwen-image-2.1', 'low', 6, True), ('qwen-image-2.1', 'auto', 40, False),
                    ('qwen-image-2.1', 'high', 40, False)):
                with self.subTest(model=model, quality=quality):
                    request = {'prompt': PROMPT, 'n': 1, 'response_format': 'b64_json', 'output_format': 'png',
                               'stream': False, 'partial_images': 0}
                    if model is not None:
                        request['model'] = model
                    if quality is not None:
                        request['quality'] = quality
                    response = await http.post(GENERATE, json=request, headers={'Authorization': 'Bearer local'})
                    self.check_image(response)
                    graph = self.backend.posts[-1]['prompt']
                    self.assertEqual(graph['458']['inputs']['steps'], steps)
                    self.assertEqual(graph['458']['inputs']['cfg'], 5 if steps == 35 else 1)
                    self.assertIs(graph['485']['inputs']['switch'], lora)
            response = await http.post(EDIT, data={'prompt': PROMPT, 'n': '1', 'stream': 'false', 'partial_images': '0'},
                                       files=[('image[]', ('first.png', png)), ('image', ('second.jpg', jpeg)),
                                              ('image[]', ('third.webp', webp))])
            self.check_image(response)
        graph = self.backend.posts[-1]['prompt']
        self.assertEqual(graph['458']['inputs']['steps'], 8)
        self.assertFalse(graph['468']['inputs']['switch'])
        self.assertEqual(self.backend.uploads[0], png)
        self.assertEqual(len(self.backend.uploads), 3)
        for index, content in enumerate(self.backend.uploads):
            with Image.open(BytesIO(content)) as image:
                self.assertEqual((image.format, image.size), ('PNG', (8, 6)))
                rgb = image.getpixel((0, 0))
                self.assertEqual(rgb.index(max(rgb)), index)

    async def test_h3_discovery_edit_and_cross_model_idempotency(self):
        from comfy_workflow_api.workflows.h3_image import MODEL
        from comfy_workflow_api.workflows.h3_image.backend import read_snapshot
        self.api.settings['h3_image']['enabled'] = True
        template, _ = read_snapshot()
        original = self.backend.request
        with BytesIO() as out:
            Image.new('RGB', (64, 96), 'pink').save(out, format='PNG')
            png = out.getvalue()

        def request(path, *args, **kwargs):
            if path.startswith('/object_info/'):
                kind = path.rsplit('/', 1)[1]
                if kind == 'MiniMaxH3ImageConditioning':
                    return {kind: {'input': {'optional': {'vae': [], 'images': ['COMFY_AUTOGROW_V3',
                            {'template': {'prefix': 'image_', 'max': 16}}]}}}}
                for node in ('model', 'clip', 'vae'):
                    if template[node]['class_type'] == kind:
                        fields = {key: [[value]] for key, value in template[node]['inputs'].items()}
                        return {kind: {'input': {'required': fields}}}
            if path.startswith('/view?'):
                return png
            return original(path, *args, **kwargs)
        self.backend.request = request
        headers = {'Idempotency-Key': str(uuid4())}
        fields = dict(prompt=PROMPT, model=MODEL, size='64x96', quality='high')
        refs = [('image[]', ('a.png', ROBOT)), ('image[]', ('b.png', png))]
        async with self.serve() as (_, http):
            self.assertEqual([m['id'] for m in (await http.get(MODELS)).json()['data']], ['chatr-omni-90k', 'qwen-image-2.1', MODEL])
            response = await http.post(EDIT, data=fields, files=refs, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(base64.b64decode(response.json()['data'][0]['b64_json']), png)
            ident = response.headers['x-request-id']
            graph = self.backend.posts[0]['prompt']
            self.assertEqual(self.backend.uploads, [ROBOT, png])
            self.assertEqual([graph['encode']['inputs'][f'images.image_{i}'] for i in (1, 2)],
                             [['ref_1', 0], ['ref_2', 0]])
            self.assertEqual((graph['sample']['inputs']['steps'], graph['sample']['inputs']['cfg']), (6, 1))
            self.check_error(await http.post(EDIT, data=fields | {'model': 'qwen-image-2.1'},
                                             files=refs, headers=headers), 409, 'request_conflict')
            replay = await http.post(EDIT, data=fields, files=refs, headers=headers)
            self.assertEqual(replay.json(), response.json())
            self.assertEqual(len(self.backend.posts), 1)
            async with Client(streamable_http_client(f'{BASE}/mcp', http_client=http)) as client:
                tools = {t.name:t for t in (await client.list_tools()).tools}
                for name in ('image_submit', 'image_generate'):
                    self.assertIn(MODEL, tools[name].input_schema['properties']['model']['enum'])
                result = await client.call_tool('image_result', {'task_id': ident})
                self.assertEqual(result.structured_content['model'], MODEL)
                self.assertEqual(result.structured_content['seed_used'], str(graph['sample']['inputs']['seed']))
                self.assertEqual(base64.b64decode(result.content[0].data), png)
        self.api.settings['h3_image']['enabled'] = False
        async with self.serve() as (_, http):
            self.check_error(await http.post(GENERATE, json={'prompt': PROMPT, 'model': MODEL}), 404, 'model_not_found')
            self.assertEqual((await http.post(EDIT, data=fields, files=refs, headers=headers)).json(), response.json())

    async def test_invalid_parameters_and_oversized_uploads_fail_before_enqueue(self):
        async with self.serve() as (_, http):
            for fields in ({}, {'prompt': ' '}, {'prompt': PROMPT, 'mask': 'x'}, {'prompt': PROMPT, 'n': True},
                           {'prompt': PROMPT, 'stream': True}, {'prompt': PROMPT, 'stream': 0},
                           {'prompt': PROMPT, 'size': '255x255'}, {'prompt': PROMPT, 'response_format': 'url'}):
                with self.subTest(fields=fields):
                    self.check_error(await http.post(GENERATE, json=fields), 400, 'invalid_request')
            self.check_error(await http.post(GENERATE, json={'prompt': PROMPT, 'model': 'other'}), 404, 'model_not_found')
            self.check_error(await http.post(EDIT, json={'prompt': PROMPT}), 415, 'unsupported_media_type')
            self.check_error(await http.post(GENERATE, content=b'[', headers={'Content-Type': 'application/json'}),
                             400, 'invalid_request')
            for image_name, content in (('image', b'not an image'), ('mask', ROBOT), ('image', ROBOT[:32])):
                response = await http.post(EDIT, data={'prompt': PROMPT}, files={image_name: ('file.png', content)})
                self.check_error(response, 400, 'invalid_request')
            files = [('image[]', ('file.png', ROBOT))] * 2
            for name, value in (('MAX_IMAGE_BYTES', len(ROBOT) - 1), ('MAX_IMAGE_TOTAL_BYTES', len(ROBOT) * 2 - 1),
                                ('MAX_IMAGE_PIXELS', 1)):
                with patch(f'comfy_workflow_api.gateway.protocols.openai_images.{name}', value):
                    self.check_error(await http.post(EDIT, data={'prompt': PROMPT}, files=files),
                                     413, 'request_too_large')
            self.check_error(await http.post(EDIT, data={'prompt': PROMPT}, files=files * 6), 400, 'invalid_request')
            webp = image_bytes('WEBP', 'blue')
            with patch('comfy_workflow_api.gateway.protocols.openai_images.MAX_IMAGE_BYTES', len(webp)):
                self.check_error(await http.post(EDIT, data={'prompt': PROMPT}, files={'image': ('x.webp', webp)}),
                                 413, 'request_too_large')
        self.assertEqual(self.backend.posts, [])

    async def test_chunked_multipart_limit_and_missing_final_boundary(self):
        headers = {'Content-Type': 'multipart/form-data; boundary=sample'}
        body = (b'--sample\r\nContent-Disposition: form-data; name="prompt"\r\n\r\nDraw a square\r\n'
                b'--sample\r\nContent-Disposition: form-data; name="image"; filename="square.png"\r\n\r\n'
                + ROBOT)

        async def chunks():
            yield body[:200]
            yield body[200:] + b'\r\n--sample--\r\n'

        spools = []

        def spool(*args, **kwargs):
            file = tempfile.SpooledTemporaryFile(*args, **kwargs)
            spools.append(file)
            return file

        with patch('starlette.formparsers.SpooledTemporaryFile', side_effect=spool):
            async with self.serve() as (_, http):
                with patch('comfy_workflow_api.gateway.protocols.openai_images.MAX_EDIT_BODY', len(body) - 1):
                    self.check_error(await http.post(EDIT, headers=headers, content=chunks()), 413, 'request_too_large')
                self.check_error(await http.post(EDIT, headers=headers, content=body), 400, 'invalid_request')
        self.assertEqual(len(spools), 2)
        self.assertTrue(all(file.closed for file in spools))
        self.assertEqual(self.backend.posts, [])

    async def test_stalled_uploads_time_out_close_spools_and_release_both_slots(self):
        async def stalled(chunk):
            yield chunk
            await asyncio.Event().wait()

        partial_edit = (b'--sample\r\nContent-Disposition: form-data; name="image"; filename="sample.png"\r\n\r\n'
                        + ROBOT)
        spools = []

        def spool(*args, **kwargs):
            file = tempfile.SpooledTemporaryFile(*args, **kwargs)
            spools.append(file)
            return file

        async with self.serve() as (_, http):
            with patch('starlette.formparsers.SpooledTemporaryFile', side_effect=spool), \
                    patch('comfy_workflow_api.gateway.protocols.openai_images._UPLOAD_SECONDS', 0.1):
                timed_out = await asyncio.wait_for(asyncio.gather(
                    http.post(GENERATE, content=stalled(b'{"prompt":'), headers={'Content-Type': 'application/json'}),
                    http.post(EDIT, content=stalled(partial_edit),
                              headers={'Content-Type': 'multipart/form-data; boundary=sample'}),
                ), timeout=2)
            for response in timed_out:
                self.check_error(response, 408, 'image_upload_timeout')
                self.assertEqual(response.headers['Connection'], 'close')
                self.assertNotIn('X-Request-Id', response.headers)
            self.assertEqual(len(spools), 1)
            self.assertTrue(spools[0].closed)
            self.assertEqual(self.backend.posts, [])

            completed = await asyncio.gather(
                http.post(GENERATE, json={'prompt': PROMPT}),
                http.post(EDIT, data={'prompt': PROMPT}, files={'image': ('ref.png', ROBOT)}),
            )
            for response in completed:
                self.check_image(response)
        self.assertEqual(len(self.backend.posts), 2)

    async def test_timeout_then_concurrent_replay_after_rebuilding_the_service(self):
        self.backend.finish_on_submit = False
        key = str(uuid4())
        headers = {'Idempotency-Key': key}
        request = {'prompt': PROMPT, 'quality': 'medium'}
        async with self.serve(wait_timeout=1) as (_, http):
            timed_out = await http.post(GENERATE, json=request, headers=headers)
            self.check_error(timed_out, 504, 'image_wait_timeout')
            task_id = timed_out.headers['x-request-id']
            self.assertNotEqual(task_id, key)
            self.assertEqual(len(self.backend.posts), 1)
        async with self.serve() as (_, http), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(http.post(GENERATE, json=request, headers=headers))
            second = tasks.create_task(http.post(GENERATE, json=request, headers=headers))
            self.backend.complete()
        self.assertEqual(self.check_image(first.result()), task_id)
        self.assertEqual(self.check_image(second.result()), task_id)
        self.assertEqual(first.result().json(), second.result().json())
        async with self.serve() as (_, http):
            conflict = await http.post(GENERATE, json=request | {'quality': 'high'}, headers=headers)
            self.check_error(conflict, 409, 'request_conflict')
        self.assertEqual(len(self.backend.posts), 1)

    async def test_queue_full_backend_unavailable_and_expired_are_distinct(self):
        self.api.settings['image_jobs']['max_pending_tasks'] = 1
        self.api.settings['retention']['max_tasks'] = 1
        self.runtime.require_ready.side_effect = BackendUnavailable
        headers = {'Idempotency-Key': 'retained'}
        async with self.serve() as (_, http), asyncio.TaskGroup() as tasks:
            response = await http.post(GENERATE, json={'prompt': PROMPT})
            self.check_error(response, 503, 'backend_unavailable')
            self.runtime.require_ready.side_effect = None
            self.backend.finish_on_submit = False
            first = tasks.create_task(http.post(GENERATE, json={'prompt': PROMPT}, headers=headers))
            await self.wait_for_posts(1)
            response = await http.post(GENERATE, json={'prompt': 'Draw an orange circle'})
            self.check_error(response, 429, 'queue_full')
            self.backend.finish_all()
            task_id = self.check_image(await first)
            self.check_image(await http.post(GENERATE, json={'prompt': 'Draw a red square'}))
            expired = await http.post(GENERATE, json={'prompt': PROMPT}, headers=headers)
            self.check_error(expired, 410, 'result_expired')
            self.assertEqual(expired.headers['x-request-id'], task_id)
        self.assertEqual(len(self.backend.posts), 2)

    async def test_two_waiters_leave_mcp_usable_and_disconnect_releases_a_slot(self):
        self.backend.finish_on_submit = False
        key = 'disconnect'
        body = json.dumps({'prompt': PROMPT}).encode()
        scope = {'type': 'http', 'method': 'POST', 'path': GENERATE, 'root_path': '', 'query_string': b'',
                 'headers': [(b'host', b'127.0.0.1:8787'), (b'content-type', b'application/json'),
                             (b'idempotency-key', key.encode())]}
        disconnect = asyncio.Event()
        messages = []
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {'type': 'http.request', 'body': body}
            await disconnect.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            messages.append(message)

        async def rejected_body():
            self.fail('A saturated request must not read its body')
            yield b''

        async with self.serve(wait_timeout=5) as (app, http), asyncio.TaskGroup() as tasks:
            closed = tasks.create_task(app(scope, receive, send))
            pending = tasks.create_task(http.post(EDIT, data={'prompt': PROMPT}, files={'image': ('ref.png', ROBOT)}))
            await self.wait_for_posts(2)
            saturated = await http.post(GENERATE, content=rejected_body(), headers={'Content-Type': 'application/json'})
            self.check_error(saturated, 429, 'image_concurrency_limited')
            async with Client(streamable_http_client(f'{BASE}/mcp', http_client=http)) as mcp:
                task_id = str(uuid4())
                submission = await mcp.call_tool('image_submit', {'request_id': task_id, 'prompt': 'Draw a sphere'})
                self.assertFalse(submission.is_error)
                status = await mcp.call_tool('image_status', {'task_id': task_id})
                self.assertEqual(status.structured_content['task_id'], task_id)
            disconnect.set()
            await asyncio.wait_for(closed, 1)
            self.assertEqual(messages, [])
            self.check_error(await http.post(GENERATE, json={}), 400, 'invalid_request')
            self.backend.finish_all()
            replay = await http.post(GENERATE, json={'prompt': PROMPT}, headers={'Idempotency-Key': key})
            self.check_image(replay)
        self.check_image(pending.result())
        self.assertEqual(len(self.backend.posts), 3)
