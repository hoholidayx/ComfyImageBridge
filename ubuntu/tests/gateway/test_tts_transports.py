"""Exercise real MCP HTTP + stdio against one independent, offline Bridge worker."""
import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import unittest
from uuid import uuid4
import wave

from comfy_workflow_api.queue_demand import protects_work, startup_demand
from support.fixtures import ROOT

if find_spec('mcp'):
    from httpx2 import AsyncClient, ConnectError
    from mcp import Client, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import AudioContent


IMAGES = {'image_submit', 'image_status', 'image_result', 'image_generate'}
TTS = {'tts_submit', 'tts_status', 'tts_result'}


@unittest.skipUnless(find_spec('mcp'), 'requires the optional MCP extra')
class TTSWireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / 'data'
        (self.root / 'isolated-mcp-test').touch()
        shutil.copytree(ROOT / 'workflows', self.root / 'workflows')
        (self.root / 'fake.gguf').write_bytes(b'GGUFtest-fixture-not-a-model')
        # No sitecustomize or inherited dependencies are needed by the fake renderer.
        fake = self.root / 'audio-fixture'
        fake.write_text(f'#!{sys.executable} -I\nimport sys\nsys.path.insert(0, {str(ROOT / "tests")!r})\n'
                        'from support.tts_wire_fixtures import fake_audio_main\nfake_audio_main()\n')
        fake.chmod(0o700)
        (self.root / 'sitecustomize.py').write_text(
            'from pathlib import Path\nfrom support.tts_wire_fixtures import install\n'
            'install(Path(__file__).resolve().parent)\n')
        self.cfg = self.root / 'settings.toml'
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.base = f'http://127.0.0.1:{self.port}'
        self.env = {
            'PYTHONPATH': os.pathsep.join(map(str, (self.root, ROOT / 'src', ROOT / 'tests'))),
            'COMFY_BRIDGE_CONFIG': str(self.cfg),
            'PYTHONUNBUFFERED': '1',
        }
        self.errlog = self.enterContext((self.root / 'stderr').open('w'))
        self.subprocesses = []
        self.addAsyncCleanup(self.stop_services)

    async def stop_services(self):
        (self.root / 'hold-image-dispatch').unlink(missing_ok=True)
        (self.root / 'allow-render').touch()
        for p in reversed(self.subprocesses):
            if p.returncode is None:
                p.terminate()
                try:
                    await asyncio.wait_for(p.wait(), 8)
                except TimeoutError:
                    p.kill()
                    await p.wait()

    async def start(self, section='', *, hold_dispatch=False, mock_idle=False):
        power = ('enabled=true\npoll_seconds=0.06\nidle_grace_seconds=0.8\n' if mock_idle else 'enabled=false\n')
        self.cfg.write_text('base_url="http://127.0.0.1:1"\ndata_dir="data"\n'
                            'poll_interval=0.04\nrequest_timeout=1\nwait_timeout=3\n'
                            '[service]\ncomfy_dir="nonexistent-comfy"\n'
                            f'[retention]\nauto_cleanup=false\n[sleep_guard]\n{power}'
                            '[environment_monitor]\nauto_start=true\ngpu_pci="0000:03:00.0"\n'
                            f'[mcp]\nhost="127.0.0.1"\nport={self.port}\n' + section)
        if hold_dispatch:
            (self.root / 'hold-image-dispatch').touch()
        if mock_idle:
            (self.root / 'simulate-os-inhibitor').touch()
            self.subprocesses.append(await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'support.tts_wire_fixtures', env={**os.environ, **self.env},
                stdin=asyncio.subprocess.DEVNULL, stdout=self.errlog, stderr=self.errlog, cwd=self.root))
        for module, tail in [
                ('gateway.worker', ['--config', str(self.cfg)]), ('server', ['--transport', 'streamable-http'])]:
            self.subprocesses.append(await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'comfy_workflow_api.' + module, '--root', str(self.root), *tail,
                env={**os.environ, **self.env}, stdin=asyncio.subprocess.DEVNULL,
                stdout=self.errlog, stderr=self.errlog, cwd=self.root))
        async with AsyncClient(trust_env=False, timeout=1) as session:
            async def healthy():
                if any(p.returncode is not None for p in self.subprocesses):
                    self.fail((self.root / 'stderr').read_text())
                try:
                    return (await session.get(self.base + '/healthz')).status_code == 200
                except (OSError, ConnectError):
                    return False
            await self.eventually(healthy)
        await self.eventually(lambda: (self.data / 'bridge-worker/environment.json').exists())
        monitor = json.loads((self.data / 'bridge-worker/environment.json').read_text())
        self.assertEqual(monitor['comfy_state'], 'stopped')
        self.assertIsNone(monitor['startup_blocker'])

    async def eventually(self, probe, timeout=15):
        async with asyncio.timeout(timeout):
            while True:
                result = probe()
                if asyncio.iscoroutine(result):
                    result = await result
                if result:
                    return result
                await asyncio.sleep(.04)

    @asynccontextmanager
    async def stdio(self):
        params = StdioServerParameters(command=sys.executable, args=[
            '-m', 'comfy_workflow_api.server', '--root', str(self.root), '--transport', 'stdio'], env=self.env)
        async with Client(stdio_client(params, errlog=self.errlog), read_timeout_seconds=12) as client:
            yield client

    @asynccontextmanager
    async def http(self):
        async with AsyncClient(trust_env=False) as transport:
            async with Client(streamable_http_client(self.base + '/mcp', http_client=transport),
                              read_timeout_seconds=12) as client:
                yield client

    async def call(self, client, name, arguments, *, error=None):
        result = await client.call_tool(name, arguments)
        if error:
            self.assertTrue(result.is_error, name)
            self.assertEqual((result.structured_content or {}).get('error_code'), error)
        else:
            self.assertFalse(result.is_error, (name, result.structured_content))
        return result

    async def test_disabled_both_transports_keep_original_discovery(self):
        await self.start()
        for transport in (self.http, self.stdio):
            async with transport() as client:
                self.assertEqual({v.name for v in (await client.list_tools()).tools}, IMAGES)
                await self.call(client, 'image_status', {'task_id': str(uuid4())}, error='task_not_found')

    async def test_bad_tts_config_does_not_disable_other_tools_or_health(self):
        # A private synthetic token for the disposable native video API.
        secret = uuid4().hex
        token_file = self.root / 'fixture.token'
        token_file.write_text(secret)
        token_file.chmod(0o600)
        await self.start('[tts]\nenabled=true\nthreads="invalid"\n'
                         '[omni]\nenabled=true\ngpu_pci="0000:03:00.0"\n'
                         f'[gateway.client_tokens]\nfixture="{token_file}"\n')
        async with AsyncClient(trust_env=False) as http:
            response = await http.get(self.base + '/api/v1/jobs', headers={'Authorization': 'Bearer ' + secret})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['items'], [])
        async with self.http() as client:
            self.assertTrue(IMAGES.issubset({v.name for v in (await client.list_tools()).tools}))
            await self.call(client, 'image_status', {'task_id': str(uuid4())}, error='task_not_found')

    async def test_stdio_disconnect_independent_http_result_and_cross_transport_replay(self):
        await self.start('[tts]\nenabled=true\n'
                         f'cli_path="{self.root / "audio-fixture"}"\nmodel_path="{self.root / "fake.gguf"}"\n',
                         hold_dispatch=True, mock_idle=True)
        await self.eventually(lambda: (self.root / 'image-dispatch-held').exists())
        task = str(uuid4())
        key = {'task_id': task}
        args = {'request_id': task, 'text': '组合图形：圆、三角、方块。', 'instruct': '节奏均匀，结尾稍慢。',
                'seed': 12345, 'voice_id': 'fixture-voice'}
        async with self.stdio() as client:
            self.assertEqual({t.name for t in (await client.list_tools()).tools}, IMAGES | TTS)
            submitted = (await self.call(client, 'tts_submit', args)).structured_content
            self.assertEqual(submitted['task_id'], task)
            self.assertIn(submitted['state'], ('queued', 'running'))
            self.assertEqual((submitted['profile'], submitted['lane']), ('breeze2-cpu', 'cpu'))
            self.assertEqual(submitted['voice_id_requested'], args['voice_id'])
            self.assertIsNone(submitted['voice_id_applied'])
            self.assertIs(submitted['voice_selection_supported'], False)
        # Submitting process is gone. Capture positive evidence while renderer
        # is held and the independent GPU dispatch thread cannot turn.
        await self.eventually(lambda: any((self.root / 'renders').glob('*')))
        self.assertTrue(protects_work(self.data))
        with startup_demand(self.data) as created:
            self.assertIsNone(created)
        async with self.http() as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertEqual(set(tools), IMAGES | TTS)
            self.assertIn('status_detail', tools['tts_status'].output_schema['required'])
            replay = (await self.call(client, 'tts_submit', args)).structured_content
            self.assertEqual(replay['state'], 'running')
            self.assertEqual(replay['task_id'], task)
            async with self.stdio() as reader:
                http, stdio = await asyncio.gather(self.call(client, 'tts_status', key),
                                                   self.call(reader, 'tts_status', key))
                for result in (http, stdio):
                    detail = result.structured_content['status_detail']
                    self.assertIn(detail['phase'], ('preparing', 'synthesizing'))
                    self.assertIsNone(detail['progress'])
                    self.assertEqual(detail['context']['lane'], 'cpu')
                    self.assertEqual(json.loads(result.content[0].text), result.structured_content)
            await self.call(client, 'tts_submit', {**args, 'voice_id': 'other'}, error='request_conflict')
            await self.call(client, 'tts_submit', {**args, 'request_id': str(uuid4()), 'profile': 'gpu-comfy'},
                            error='profile_disabled')
            guard_state = self.data / 'sleep-guard/state.json'
            def watching():
                state = json.loads(guard_state.read_text())
                # Some implementations also hold an executor lease while rendering.
                if (state.get('phase') == 'watching' and state.get('bridge_queue_active') is True
                        and state.get('queued_or_running') is None):  # disconnected Comfy
                    return state['heartbeat']
            first = await self.eventually(watching)
            measure_grace = asyncio.get_running_loop().time()
            await self.eventually(lambda: (stamp := watching()) and stamp != first)
            (self.root / 'allow-render').touch()
            async def done():
                info = (await self.call(client, 'tts_status', key)).structured_content
                self.assertNotIn(info['state'], ('failed', 'expired'), info)
                return info['state'] == 'completed'
            await self.eventually(done)
            result = await self.call(client, 'tts_result', key)
        self.assertFalse(protects_work(self.data))
        self.assertFalse((self.root / 'unexpected-comfy-start').exists())
        self.assertTrue((self.root / 'hold-image-dispatch').exists())
        [audio] = result.content
        self.assertIsInstance(audio, AudioContent)
        self.assertEqual(audio.mime_type, 'audio/wav')
        raw = base64.b64decode(audio.data, validate=True)
        with wave.open(BytesIO(raw)) as clip:
            self.assertEqual((clip.getframerate(), clip.getnchannels(), clip.getsampwidth()), (24000, 1, 2))
            self.assertEqual(clip.readframes(clip.getnframes()), b'\x10\x00' * 1200)
        meta = result.structured_content
        self.assertEqual((meta['task_id'], meta['sha256'], meta['bytes']), (task, hashlib.sha256(raw).hexdigest(), len(raw)))
        self.assertEqual(meta['seed'], args['seed'])
        self.assertEqual(meta['voice_id_requested'], args['voice_id'])
        self.assertIsNone(meta['voice_id_applied'])
        self.assertIs(meta['voice_selection_supported'], False)
        async with self.stdio() as client:
            replay = (await self.call(client, 'tts_submit', args)).structured_content
            self.assertEqual(replay['state'], 'completed')
            again = await self.call(client, 'tts_result', key)
            self.assertEqual((again.content, again.structured_content), (result.content, result.structured_content))
        # Consume the same fixture WAV through the shipped host adapter, not via
        # the LLM projection that loses MCP AudioContent.
        state_dir = self.root / 'attachment-receipts'
        fetch = await asyncio.create_subprocess_exec(
            sys.executable, str(ROOT / 'examples/tts_attachment.py'), '--url', self.base + '/mcp',
            '--state-dir', str(state_dir), '--conversation', 'synthetic', '--task-id', task,
            env={**os.environ, 'PYTHONPATH': str(ROOT / 'src')}, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=self.errlog)
        projection, _ = await asyncio.wait_for(fetch.communicate(), 12)
        self.assertEqual(fetch.returncode, 0, (self.root / 'stderr').read_text())
        receipt = json.loads(projection)
        self.assertEqual((receipt['delivery_state'], receipt['sha256']), ('ready', hashlib.sha256(raw).hexdigest()))
        [attachment] = state_dir.glob('*/*.wav')
        self.assertEqual(attachment.read_bytes(), raw)
        self.assertNotIn(audio.data, projection.decode())
        def guard_released():
            state = json.loads(guard_state.read_text())
            return state.get('phase') == 'stopped' and state.get('reason') == 'queue_empty_and_no_requests'
        await self.eventually(guard_released)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - measure_grace, .8)
        self.assertFalse((self.root / 'unexpected-comfy-start').exists())
        self.assertEqual(len(list((self.root / 'renders').iterdir())), 1)
        self.assertNotIn(args['text'], (self.root / 'stderr').read_text())
        self.assertNotIn(args['instruct'], (self.root / 'stderr').read_text())
