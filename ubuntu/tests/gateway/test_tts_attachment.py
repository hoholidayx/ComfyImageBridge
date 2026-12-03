"""Offline host attachment contract, including a real MCP SDK call with synthetic audio."""
import base64
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from io import BytesIO
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4
import wave

from comfy_workflow_api.workflows.tts.audio import MAX_WAV_BYTES, audio_metadata

if find_spec('mcp'):
    from mcp import Client
    from mcp.server import MCPServer
    from mcp.types import AudioContent, CallToolResult

    _spec = spec_from_file_location('tts_attachment', Path(__file__).resolve().parents[2] / 'examples/tts_attachment.py')
    adapter = module_from_spec(_spec)
    _spec.loader.exec_module(adapter)


def chunk(name, body):
    return struct.pack('<4sI', name, len(body)) + body + (b'\0' if len(body) % 2 else b'')


def riff(*chunks):
    body = b'WAVE' + b''.join(chunks)
    return b'RIFF' + struct.pack('<I', len(body)) + body


FMT = struct.pack('<HHIIHH', 1, 1, 24000, 48000, 2, 16)
FORMAT = chunk(b'fmt ', FMT)
FRAMES = chunk(b'data', b'\0\0' * 24)
WAV = riff(FORMAT, FRAMES)


class WavTests(unittest.TestCase):
    def test_verified_header_data_metadata_optional_chunks(self):
        for fmt in (FMT, FMT + b'\0\0', struct.pack('<HHIIHHHHI', 0xfffe, 1, 24000, 48000, 2, 16, 22, 16, 4)
                    + bytes.fromhex('0100000000001000800000aa00389b71')):
            data = riff(chunk(b'JUNK', b'abc'), chunk(b'fmt ', fmt), FRAMES)
            with wave.open(BytesIO(data)) as stream:
                self.assertEqual(stream.getnframes(), 24)
            meta = audio_metadata(data)
            self.assertEqual((meta['frames'], meta['sample_rate'], meta['channels'], meta['sample_width'],
                              meta['duration_seconds'], meta['bytes']), (24, 24000, 1, 2, 0.001, len(data)))

    def test_rejects_invalid_or_oversized_audio(self):
        fixtures = [WAV[:-1], WAV + b'extra', b'x' + WAV[1:], riff(FORMAT, chunk(b'data', b'')),
                    riff(FORMAT, FRAMES, FRAMES), riff(FORMAT, FORMAT, FRAMES), riff(FRAMES, FORMAT),
                    riff(FORMAT, chunk(b'data', b'1')), riff(chunk(b'fmt ', FMT[:14]), FRAMES),
                    riff(chunk(b'fmt ', struct.pack('<HHIIHH', 1, 1, 24000, 48001, 2, 16)), FRAMES),
                    riff(chunk(b'fmt ', struct.pack('<HHIIHH', 3, 1, 24000, 48000, 2, 16)), FRAMES),
                    riff(FORMAT, FRAMES, *(chunk(b'junk', b'') for _ in range(256))),
                    riff(FORMAT, FRAMES, struct.pack('<4sI', b'JUNK', 3) + b'ab'),
                    b'0' * (MAX_WAV_BYTES + 1)]
        for i, data in enumerate(fixtures):
            with self.subTest(case=i), self.assertRaises(ValueError):
                audio_metadata(data)
        with self.assertRaises(ValueError):
            audio_metadata(WAV, max_seconds=0.0009)


@unittest.skipUnless(find_spec('mcp'), 'requires MCP extra')
class AttachmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.task = str(uuid4())
        self.conversation = '../test/../../only-an-opaque-id'
        self.meta = dict(audio_metadata(WAV), task_id=self.task, state='completed', profile='breeze2-cpu', lane='cpu',
                         mime_type='audio/wav', seed=555, voice_id_requested='novia', voice_id_applied=None,
                         voice_selection_supported=False, unrelated_private_value='never copied')

    def raw(self, meta=None, data=None, mime='audio/wav'):
        return CallToolResult(content=[AudioContent(type='audio', mime_type=mime,
                              data=base64.b64encode(WAV).decode() if data is None else data)],
                              structured_content=self.meta if meta is None else meta)

    def record(self, result=None):
        return adapter.record_completion(self.state, self.conversation, self.task, self.raw() if result is None else result)

    def test_metadata_checks_never_stage_invalid_output(self):
        for result in (self.raw(data='invalid!'), self.raw(mime='audio/mpeg'), CallToolResult(content=[]),
                       self.raw(dict(self.meta, bytes=len(WAV) + 1)), self.raw(dict(self.meta, sha256='0' * 64)),
                       self.raw(dict(self.meta, task_id=str(uuid4()))), self.raw(dict(self.meta, frames=1)),
                       self.raw(dict(self.meta, channels=True)), self.raw(dict(self.meta, duration_seconds=9)),
                       self.raw(dict(self.meta, profile='gpu')), self.raw(dict(self.meta, voice_id_applied='novia'))):
            with self.assertRaises(ValueError):
                self.record(result)
        with self.assertRaises(ValueError):
            adapter.record_completion(self.state, self.conversation, '../not-uuid', self.raw())
        self.assertEqual(list(self.state.iterdir()), [])

    def test_concurrent_replay_is_one_attachment_and_message_per_conversation(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            outputs = list(pool.map(lambda _: self.record(), range(6)))
        self.assertTrue(all(r == outputs[0] for r in outputs))
        self.assertEqual(outputs[0]['delivery_state'], 'ready')
        local = next(self.state.glob('*/*.wav'))
        self.assertEqual(local.read_bytes(), WAV)
        self.assertEqual(local.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(str(self.state), json.dumps(outputs[0]))
        self.assertNotIn('unrelated_private_value', json.dumps(outputs))
        calls = []

        def send(conversation, path, mime, key):
            self.assertEqual((conversation, path, mime), (self.conversation, local, 'audio/wav'))
            calls.append(key)
            return 'confirmed-host-message-id'

        with ThreadPoolExecutor(max_workers=4) as pool:
            sent = list(pool.map(lambda _: adapter.deliver_once(self.state, self.conversation, self.task, send), range(6)))
        self.assertEqual(calls, [outputs[0]['attachment_id']])
        self.assertEqual([r['delivery_state'] for r in sent], ['delivered'] * 6)
        self.assertNotIn('message_id', sent[0])
        self.assertEqual(json.loads(next(self.state.glob('*/*.json')).read_text())['message_id'], 'confirmed-host-message-id')
        other = adapter.record_completion(self.state, 'another', self.task, self.raw())
        self.assertNotEqual(other['attachment_id'], outputs[0]['attachment_id'])
        self.assertEqual(other['delivery_state'], 'ready')
        self.assertEqual(len(list(self.state.glob('*/*.wav'))), 2)

    def test_ambiguous_send_reuses_same_key_and_checks_media(self):
        self.record()
        accepted = {}

        def timeout_after_send(_, path, __, key):
            accepted[key] = 'msg-007'
            raise TimeoutError('host lost ack')

        with self.assertRaises(TimeoutError):
            adapter.deliver_once(self.state, self.conversation, self.task, timeout_after_send)
        self.assertEqual(self.record()['delivery_state'], 'sending')
        ack = adapter.deliver_once(self.state, self.conversation, self.task, lambda _c, _p, _m, key: accepted[key])
        self.assertEqual(ack['delivery_state'], 'delivered')
        self.assertEqual(len(accepted), 1)
        with self.assertRaises(ValueError):
            self.record(self.raw(dict(self.meta, seed=556)))
        next(self.state.glob('*/*.wav')).write_bytes(WAV[:-1])
        with self.assertRaises(ValueError):
            adapter.deliver_once(self.state, self.conversation, self.task, lambda *_: self.fail('corrupt file sent'))

    async def test_raw_mcp_result_reconnect_and_cached_receipt(self):
        server = MCPServer('synthetic-tts')
        calls = []

        @server.tool(structured_output=True)
        def tts_status(task_id: str) -> dict[str, str]:
            calls.append('status')
            return {'task_id': task_id, 'state': 'running' if len(calls) == 1 else 'completed'}

        @server.tool()
        def tts_result(task_id: str) -> CallToolResult:
            calls.append('result')
            return self.raw()

        async with Client(server) as client:
            first = await adapter.fetch_attachment(client, self.state, self.conversation, self.task, poll_seconds=0.01)
        async with Client(server) as client:
            again = await adapter.fetch_attachment(client, self.state, self.conversation, self.task)
        self.assertEqual(first, again)
        self.assertEqual(calls, ['status', 'status', 'result'])
        self.assertEqual(first['delivery_state'], 'ready')
