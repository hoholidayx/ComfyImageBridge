"""Host-side raw MCP audio adapter. Only the small returned projection belongs in Pi."""
import argparse
import asyncio
import base64
from contextlib import asynccontextmanager, contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import tempfile
from urllib.parse import urlsplit
from uuid import UUID

from httpx2 import AsyncClient
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.types import AudioContent

from comfy_workflow_api.workflows.tts.audio import MAX_WAV_BYTES, audio_metadata
from comfy_workflow_api.workflows.tts.config import MAX_SEED


def _id(task_id):
    if not isinstance(task_id, str) or str(UUID(task_id)) != task_id:
        raise ValueError('Expected a canonical task UUID')
    return task_id


def _meta(data, task_id, wav):
    info = audio_metadata(wav)
    if not isinstance(data, dict) or not (
        data.get('task_id') == task_id and data.get('state') == 'completed'
        and data.get('mime_type') == 'audio/wav' and data.get('profile') == 'breeze2-cpu'
        and data.get('lane') == 'cpu' and type(data.get('seed')) is int and 0 <= data['seed'] <= MAX_SEED
        and 'voice_id_requested' in data and 'voice_id_applied' in data and data['voice_id_applied'] is None
        and data.get('voice_selection_supported') is False
    ):
        raise ValueError('Mismatched TTS result metadata')
    voice = data['voice_id_requested']
    if voice is not None and (not isinstance(voice, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', voice)):
        raise ValueError('Invalid voice ID in result')
    for name, value in info.items():
        if name == 'sample_width' and name not in data:
            continue
        actual = data.get(name)
        if name == 'duration_seconds':
            if type(actual) not in (int, float) or not math.isclose(actual, value, rel_tol=0, abs_tol=1e-7):
                raise ValueError('WAV duration did not match the receipt')
        elif type(actual) is not type(value) or actual != value:
            raise ValueError(f'WAV {name} did not match the receipt')
    # Never copy arbitrary server-provided fields or private prompts to the host receipt.
    return {**info, **{key: data[key] for key in ('task_id', 'state', 'mime_type', 'seed', 'profile', 'lane',
                                                  'voice_id_requested', 'voice_id_applied', 'voice_selection_supported')}}


def _error_code(data, default):
    code = data.get('error_code') if isinstance(data, dict) else None
    return code if isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code) else default


def _raw_audio(task_id, result):
    if result.is_error:
        raise ValueError('tts_result: ' + _error_code(result.structured_content, 'unavailable'))
    if len(result.content) != 1 or not isinstance(result.content[0], AudioContent):
        raise ValueError('Expected one successful MCP AudioContent')
    block = result.content[0]
    limit = 4 * ((MAX_WAV_BYTES + 2) // 3)
    if block.mime_type != 'audio/wav' or not 0 < len(block.data) <= limit:
        raise ValueError('Invalid audio MIME or length')
    wav = base64.b64decode(block.data, validate=True)
    return _meta(result.structured_content, _id(task_id), wav), wav


def _sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staging = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(staging, path)
            _sync_dir(path.parent)
        finally:
            staging.unlink(missing_ok=True)


def _read(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError('Local attachment or receipt exceeds the size limit')
    return value


@contextmanager
def _slot(state_dir, conversation_id, task_id):
    _id(task_id)
    if not isinstance(conversation_id, str) or not 1 <= len(conversation_id) <= 1024:
        raise ValueError('Expected an opaque conversation ID')
    # state_dir is trusted PRIVATE HOST configuration. No path comes from model/tool output.
    root = Path(state_dir)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = root / hashlib.sha256(conversation_id.encode()).hexdigest()
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink():
        raise ValueError('Invalid attachment directory')
    _sync_dir(root)
    fd = os.open(folder / (task_id + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        identity = hashlib.sha256(f'{folder.name}/{task_id}'.encode()).hexdigest()
        yield folder / (task_id + '.wav'), folder / (task_id + '.json'), 'tts-' + identity


def _saved(wav_path, receipt_path, handle):
    try:
        receipt = json.loads(_read(receipt_path, 8192))
    except FileNotFoundError:
        return None
    wav = _read(wav_path, MAX_WAV_BYTES)
    meta = _meta(receipt, wav_path.stem, wav)
    if receipt.get('attachment_id') != handle or receipt.get('delivery_state') not in ('ready', 'sending', 'delivered'):
        raise ValueError('Invalid local attachment receipt')
    state = receipt['delivery_state']
    result = {**meta, 'attachment_id': handle, 'delivery_state': state}
    if state == 'delivered':
        result['message_id'] = _message_id(receipt.get('message_id'))
    return result


def _message_id(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or not value.isprintable():
        raise ValueError('The host did not confirm a message ID')
    return value


def _project(receipt):
    # Host-private registry owns paths, conversation IDs, downstream message IDs and the bytes.
    return {k: v for k, v in receipt.items() if k != 'message_id'}


def record_completion(state_dir, conversation_id, task_id, raw_result):
    """Atomically register a verified WAV; never send a message or claim remote delivery."""
    meta, wav = _raw_audio(task_id, raw_result)
    with _slot(state_dir, conversation_id, task_id) as (wav_path, rpath, handle):
        old = _saved(wav_path, rpath, handle)
        if old is not None:
            if any(old[k] != v for k, v in meta.items()):
                raise ValueError('A different recording already owns this task ID')
            return _project(old)
        # Receipt is the commit point; an orphan WAV after a crash can be replaced safely.
        _write(wav_path, wav)
        receipt = {**meta, 'attachment_id': handle, 'delivery_state': 'ready'}
        _write(rpath, json.dumps(receipt).encode())
        return _project(receipt)


def deliver_once(state_dir, conversation_id, task_id, send_idempotent):
    """Call the host adapter with (conversation_id, path, mime_type, idempotency_key).

    The callback MUST support upstream message idempotency with this key and return the
    confirmed external message ID. A timeout/crash after remote acceptance leaves 'sending';
    a retry uses the same key. Without this guarantee use record_completion only; reconcile
    an uncertain send at the host before retrying. No Orca/Pi send capability is assumed.
    """
    with _slot(state_dir, conversation_id, task_id) as (wav_path, rpath, handle):
        receipt = _saved(wav_path, rpath, handle)
        if receipt is None:
            raise ValueError('No verified local attachment')
        if receipt['delivery_state'] != 'delivered':
            receipt['delivery_state'] = 'sending'
            _write(rpath, json.dumps(receipt).encode())
            message = send_idempotent(conversation_id, wav_path, receipt['mime_type'], handle)
            receipt.update(delivery_state='delivered', message_id=_message_id(message))
            _write(rpath, json.dumps(receipt).encode())
        return _project(receipt)


async def fetch_attachment(client, state_dir, conversation_id, task_id, *, wait_seconds=1200, poll_seconds=1):
    """Poll/receive via an existing raw MCP client, before LLM content conversion."""
    _id(task_id)
    if not 0 < wait_seconds <= 86400 or not 0 < poll_seconds <= 30:
        raise ValueError('Invalid wait or poll interval')

    def cached():
        with _slot(state_dir, conversation_id, task_id) as (wav_path, rpath, handle):
            old = _saved(wav_path, rpath, handle)
            return _project(old) if old else None

    async with asyncio.timeout(wait_seconds):
        existing = await asyncio.to_thread(cached)
        if existing is not None:
            return existing
        args = {'task_id': task_id}
        while True:
            result = await client.call_tool('tts_status', args)
            status = result.structured_content
            if result.is_error:
                raise RuntimeError('tts_status: ' + _error_code(status, 'unavailable'))
            if not isinstance(status, dict) or status.get('task_id') != task_id:
                raise RuntimeError('TTS status belongs to a different task')
            state = status.get('state')
            if state == 'completed':
                break
            if state in ('failed', 'expired'):
                raise RuntimeError('tts_status: ' + _error_code(status, state))
            if state not in ('queued', 'running'):
                raise RuntimeError('Unexpected TTS state')
            delay = (status.get('status_detail') or {}).get('poll_after_seconds')
            await asyncio.sleep(delay if type(delay) is int and 0 < delay <= 30 else poll_seconds)
        result = await client.call_tool('tts_result', args)
        return await asyncio.to_thread(record_completion, state_dir, conversation_id, task_id, result)


@asynccontextmanager
async def _connect(args):
    if args.url:
        u = urlsplit(args.url)
        if not (u.scheme in ('http', 'https') and u.hostname and u.username is None and not u.query and not u.fragment):
            raise ValueError('Use a configured HTTP(S) MCP URL without credentials, query or fragment')
        async with AsyncClient(trust_env=False) as http:
            async with Client(streamable_http_client(args.url, http_client=http)) as client:
                yield client
    else:
        # Both the ssh alias and deployment root are operator-supplied, never agent/MCP parameters.
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]{0,252}', args.ssh_alias):
            raise ValueError('Invalid SSH alias')
        if not args.remote_root or not args.remote_root.startswith('/'):
            raise ValueError('--remote-root requires an absolute Ubuntu deployment path')
        command = [args.remote_root.rstrip('/') + '/.venv/bin/comfy-image-mcp',
                   '--transport', 'stdio', '--root', args.remote_root]
        if args.remote_config is not None:
            if not args.remote_config.startswith('/'):
                raise ValueError('--remote-config requires an absolute Ubuntu configuration file')
            command[:0] = ['env', 'COMFY_BRIDGE_CONFIG=' + args.remote_config]
        remote = shlex.join(command)
        endpoint = StdioServerParameters(command='ssh', args=['-T', '-oBatchMode=yes', '--', args.ssh_alias, remote])
        async with Client(endpoint) as client:
            yield client


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument('--url', help='Configured Streamable HTTP MCP URL')
    transport.add_argument('--ssh-alias', help='Configured SSH host alias for native stdio')
    parser.add_argument('--remote-root', help='Absolute Ubuntu Bridge deployment for SSH stdio')
    parser.add_argument('--remote-config', help='Optional absolute private config FILE for SSH stdio (not its contents)')
    parser.add_argument('--state-dir', required=True, type=Path, help='Private host attachment directory')
    parser.add_argument('--conversation', required=True, help='Opaque, host-assigned conversation ID')
    parser.add_argument('--task-id', required=True, help='Previously accepted canonical TTS UUID')
    parser.add_argument('--wait-seconds', type=float, default=1200)
    args = parser.parse_args()
    if args.url and (args.remote_root or args.remote_config):
        parser.error('--remote-root and --remote-config apply only to SSH')
    _id(args.task_id)

    async def run():
        async with _connect(args) as client:
            return await fetch_attachment(client, args.state_dir, args.conversation, args.task_id,
                                          wait_seconds=args.wait_seconds)

    print(json.dumps(asyncio.run(run()), ensure_ascii=False))


if __name__ == '__main__':
    main()
