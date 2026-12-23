"""Exercise real MCP pipes and a detached worker using disposable deployment roots."""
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
import signal
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from comfy_workflow_api.operations.bridge.control import ServiceControl
from comfy_workflow_api.operations.bridge.worker_control import WorkerControl
from comfy_workflow_api.workflows.image_jobs.service import worker_lock
from support.fixtures import PALETTE, ROBOT, ROOT

if find_spec('mcp'):
    from httpx2 import AsyncClient
    from mcp import Client, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    from PIL import Image, PngImagePlugin
    from comfy_workflow_api.gateway.protocols.mcp_slots import CallSlots
    from comfy_workflow_api.gateway.protocols.mcp import MAX_HTTP_BODY


TOOLS = {'image_generate', 'image_submit', 'image_status', 'image_result'}


@unittest.skipUnless(find_spec('mcp'), 'requires the optional MCP extra')
class StdioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root/'.venv').symlink_to(sys.prefix)
        (self.root/'ubuntu/scripts').mkdir(parents=True)
        shutil.copy2(ROOT/'ubuntu/scripts/bridge-worker.sh', self.root/'ubuntu/scripts/bridge-worker.sh')
        shutil.copytree(ROOT/'workflows', self.root/'workflows')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        config = self.root/'settings.toml'
        config.write_text('base_url="http://127.0.0.1:1"\ndata_dir="data"\n'
                          'poll_interval=0.03\nrequest_timeout=1\nwait_timeout=4\n'
                          '[service]\ncomfy_dir="fake-comfy"\n[retention]\nauto_cleanup=false\n'
                          f'[mcp]\nhost="127.0.0.1"\nport={self.port}\n')
        (self.root/'sitecustomize.py').write_text(
            'from pathlib import Path\nfrom support.stdio_backend import install\n'
            'install(Path(__file__).resolve().parent)\n')
        source_paths = [str(self.root), str(ROOT/'tests')]
        if os.environ.get('PYTHONPATH'):
            source_paths.append(os.environ['PYTHONPATH'])
        self.env = {'PYTHONPATH': os.pathsep.join(source_paths), 'COMFY_BRIDGE_CONFIG': str(config)}
        self.enterContext(patch.dict(os.environ, self.env))
        self.args = ['-m', 'comfy_workflow_api.server', '--root', str(self.root), '--transport', 'stdio']
        self.command = str(self.root/'.venv/bin/python')
        self.control = WorkerControl(self.root)
        self.stderr = self.enterContext((self.root/'stderr.log').open('w'))

    @asynccontextmanager
    async def client(self):
        params = StdioServerParameters(command=self.command, args=self.args, env=self.env)
        async with Client(stdio_client(params, errlog=self.stderr), read_timeout_seconds=15) as client:
            yield client

    async def raw(self):
        process = await asyncio.create_subprocess_exec(self.command, *self.args, stdin=asyncio.subprocess.PIPE,
                                                       stdout=asyncio.subprocess.PIPE, stderr=self.stderr)

        async def cleanup():
            if process.returncode is None:
                process.kill()
            await process.wait()
        self.addAsyncCleanup(cleanup)
        await self.send(process, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-11-25', 'capabilities': {}, 'clientInfo': {'name': 'fixture', 'version': '1'}}})
        response = json.loads(await asyncio.wait_for(process.stdout.readline(), 15))
        self.assertEqual(response['result']['serverInfo']['name'], 'comfy-image-mcp')
        await self.send(process, {'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        return process

    @staticmethod
    async def send(process, message):
        process.stdin.write(json.dumps(message).encode() + b'\n')
        await process.stdin.drain()

    async def discover(self):
        async with self.client() as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    async def worker_command(self, action):
        proc = await asyncio.create_subprocess_exec(str(self.root/'ubuntu/scripts/bridge-worker.sh'), action,
                                                    stdout=asyncio.subprocess.PIPE, stderr=self.stderr)
        output, _ = await asyncio.wait_for(proc.communicate(), 25)
        self.assertEqual(proc.returncode, 0, (self.root/'stderr.log').read_text())
        return json.loads(output)

    async def test_sdk_discovery_and_read_only_access_with_foreign_worker_lock(self):
        config = Path(self.env['COMFY_BRIDGE_CONFIG'])
        config.write_text(config.read_text().replace('host="127.0.0.1"', 'host="unused-http-interface"'))
        with worker_lock(self.control.lock_file.parent):
            self.assertEqual(await self.discover(), TOOLS)
            async with self.client() as client:
                self.assertEqual({tool.name for tool in (await client.list_tools()).tools}, TOOLS)
                task = str(uuid4())
                result = await client.call_tool('image_status', {'task_id': task})
                self.assertEqual(result.structured_content['error_code'], 'task_not_found')
                result = await client.call_tool('image_submit', {'request_id': task, 'prompt': 'A square'})
                self.assertEqual(result.structured_content['error_code'], 'worker_unavailable')
            probe = await asyncio.create_subprocess_exec(
                sys.executable, str(ROOT/'examples/verify_image_mcp.py'), '--stdio-root', str(self.root),
                stdout=asyncio.subprocess.PIPE, stderr=self.stderr)
            output, _ = await asyncio.wait_for(probe.communicate(), 20)
            self.assertEqual(probe.returncode, 0, (self.root/'stderr.log').read_text())
            self.assertEqual(json.loads(output), {
                'tools': sorted(TOOLS), 'unknown_task': 'task_not_found',
                'wait_timeout_seconds': {'minimum': 1, 'default': 180, 'maximum': 180},
                'models': ['chatr-omni-90k', 'qwen-image-2.1'], 'presets': ['fast', 'quality'],
            })
        self.assertFalse(self.control.state_file.exists())

    async def test_large_wire_frame_and_oversize_before_newline(self):
        with worker_lock(self.control.lock_file.parent):
            process = await self.raw()
            process.stdin.write(b' ' * 100_000 + b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
            await process.stdin.drain()
            response = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
            self.assertEqual({tool['name'] for tool in response['result']['tools']}, TOOLS)
            # A peer need not send a newline or EOF for the server to enforce its limit.
            for _ in range(MAX_HTTP_BODY // (1024 * 1024)):
                process.stdin.write(b' ' * (1024 * 1024))
                await process.stdin.drain()
            process.stdin.write(b'x')
            await process.stdin.drain()
            self.assertEqual(await asyncio.wait_for(process.wait(), 10), 0)
            self.assertEqual(await process.stdout.read(), b'')
            self.assertIn('exceeds', (self.root/'stderr.log').read_text())
            self.assertFalse((self.root/'posts').exists())

    async def wait_for_posts(self, count):
        path = self.root/'posts'
        async with asyncio.timeout(10):
            while not path.exists() or len(path.read_text().splitlines()) < count:
                await asyncio.sleep(.03)

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux process identity, flock ownership and pidfd')
    async def test_two_cold_starts_eof_http_replay_and_worker_recovery(self):
        self.addCleanup(self.control.run, 'stop')
        discovered = await asyncio.gather(self.discover(), self.discover())
        self.assertEqual(discovered, [TOOLS, TOOLS])
        worker = self.control.status()
        self.assertTrue(worker['healthy'] and worker['owned_process'] and worker['ignores_sighup'])
        pid = worker['lock_owner']
        self.assertEqual((await self.worker_command('start'))['lock_owner'], pid)
        self.assertEqual((await self.worker_command('status'))['lock_owner'], pid)
        self.assertEqual(os.getsid(pid), pid)
        self.assertEqual(os.readlink(f'/proc/{pid}/fd/0'), '/dev/null')
        self.assertEqual(os.readlink(f'/proc/{pid}/fd/1'), str(self.control.log))
        self.assertEqual(os.readlink(f'/proc/{pid}/fd/2'), str(self.control.log))
        os.kill(pid, signal.SIGHUP)
        self.assertEqual(ServiceControl(self.root).status()['state'], 'stopped')

        task = str(uuid4())
        info = PngImagePlugin.PngInfo()
        info.add_text('fixture', 'A' * 80_000)
        with Image.open(BytesIO(ROBOT)) as image, BytesIO() as buffer:
            image.save(buffer, format='PNG', pnginfo=info)
            large_reference = buffer.getvalue()
        references = (large_reference, PALETTE)
        request = {'request_id': task, 'prompt': 'Two squares', 'images': [
            base64.b64encode(png).decode() for png in references]}
        process = await self.raw()
        await self.send(process, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                                  'params': {'name': 'image_generate', 'arguments': request}})
        await self.wait_for_posts(1)
        process.stdin.close()
        self.assertEqual(await asyncio.wait_for(process.wait(), 5), 0)
        self.assertEqual(self.control.status()['lock_owner'], pid)
        (self.root/'finish').touch()
        key = {'task_id': task}
        async with self.client() as client, asyncio.timeout(30):
            while (await client.call_tool('image_status', key)).structured_content['state'] != 'completed':
                await asyncio.sleep(.03)
            result = await client.call_tool('image_result', key)
            self.assertEqual(base64.b64decode(result.content[0].data), ROBOT)
            self.assertEqual(result.structured_content['sha256'], hashlib.sha256(ROBOT).hexdigest())
            self.assertEqual((self.root/'uploads').read_text().splitlines(),
                             [hashlib.sha256(png).hexdigest() for png in references])
            http = ServiceControl(self.root)
            self.addCleanup(http.run, 'stop')
            self.assertTrue((await asyncio.to_thread(http.run, 'start'))['healthy'])
            url = f'http://127.0.0.1:{self.port}/mcp'
            async with AsyncClient(trust_env=False) as session, Client(streamable_http_client(url, http_client=session)) as other:
                replay = await other.call_tool('image_generate', request)
                self.assertEqual(replay.structured_content, result.structured_content)
                self.assertEqual(replay.content, result.content)
                conflict = await other.call_tool('image_submit', dict(request, prompt='Changed shapes'))
                self.assertEqual(conflict.structured_content['error_code'], 'request_conflict')
                self.assertEqual(self.control.status()['lock_owner'], pid)
                (self.root/'finish').unlink()
                interrupted = {'request_id': str(uuid4()), 'prompt': 'A green circle'}
                await client.call_tool('image_submit', interrupted)
                await self.wait_for_posts(2)
                os.kill(pid, signal.SIGKILL)
                async with asyncio.timeout(3):
                    while self.control.ready():
                        await asyncio.sleep(.02)
                self.assertEqual((await session.get(f'http://127.0.0.1:{self.port}/healthz')).status_code, 503)
                self.assertEqual((await client.call_tool('image_result', key)).content, result.content)
                unavailable = await client.call_tool('image_submit', {'request_id': str(uuid4()), 'prompt': 'A disk'})
                self.assertEqual(unavailable.structured_content['error_code'], 'worker_unavailable')
        async with self.client() as client:
            self.assertNotEqual(self.control.status()['lock_owner'], pid)
            await asyncio.to_thread(http.run, 'stop')
            self.assertTrue(self.control.ready())
            (self.root/'finish').touch()
            resumed = await client.call_tool('image_generate', interrupted)
            self.assertEqual(resumed.structured_content['task_id'], interrupted['request_id'])
            self.assertEqual((await client.call_tool('image_generate', request)).content, result.content)
        self.assertEqual(len((self.root/'posts').read_text().splitlines()), 2)
        last_pid = self.control.status()['lock_owner']
        self.assertNotEqual((await self.worker_command('restart'))['lock_owner'], last_pid)
        self.assertEqual((await self.worker_command('stop'))['state'], 'stopped')

    @unittest.skipUnless(sys.platform == 'linux', 'requires the detached Linux worker')
    async def test_global_wait_slots_and_stdio_cancellation(self):
        http = ServiceControl(self.root)
        self.addCleanup(self.control.run, 'stop')
        self.addCleanup(http.run, 'stop')
        self.assertTrue((await asyncio.to_thread(http.run, 'start'))['healthy'])
        raw = await self.raw()
        first, second, more = ({'request_id': str(uuid4()), 'prompt': 'A cube'} for _ in range(3))
        await self.send(raw, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                              'params': {'name': 'image_generate', 'arguments': first}})
        await self.wait_for_posts(1)
        url = f'http://127.0.0.1:{self.port}/mcp'
        async with AsyncClient(trust_env=False) as session, self.client() as third:
            async with Client(streamable_http_client(url, http_client=session)) as direct, asyncio.TaskGroup() as tasks:
                waiting = tasks.create_task(direct.call_tool('image_generate', second))
                await self.wait_for_posts(2)
                limited = await third.call_tool('image_generate', more)
                self.assertEqual(limited.structured_content['error_code'], 'image_concurrency_limited')
                uploads = CallSlots(self.control.lock_file.parent, 'upload')
                with uploads.claim() as lease1, uploads.claim() as lease2:
                    self.assertTrue(lease1 and lease2)
                    submitting = tasks.create_task(third.call_tool('image_submit', more))
                    status = await third.call_tool('image_status', {'task_id': first['request_id']})
                    self.assertEqual(status.structured_content['task_id'], first['request_id'])
                    self.assertFalse(submitting.done())
                accepted = await submitting
                self.assertEqual(accepted.structured_content['task_id'], more['request_id'])
                await self.send(raw, {'jsonrpc': '2.0', 'method': 'notifications/cancelled',
                                      'params': {'requestId': 2, 'reason': 'End the wait'}})
                async with asyncio.timeout(5):
                    while True:
                        retried = await third.call_tool('image_generate', dict(first, wait_timeout_seconds=1))
                        if retried.structured_content.get('error_code') != 'image_concurrency_limited':
                            break
                        await asyncio.sleep(.03)
                self.assertEqual(retried.structured_content['error_code'], 'image_wait_timeout')
                self.assertEqual(retried.structured_content['task_id'], first['request_id'])
                (self.root/'finish').touch()
            self.assertFalse(waiting.result().is_error)
        raw.stdin.close()
        self.assertEqual(await asyncio.wait_for(raw.wait(), 5), 0)
        self.assertEqual(len((self.root/'posts').read_text().splitlines()), 3)
