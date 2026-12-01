from binascii import crc32
import http.client
import io
import json
import re
import struct
import time
import urllib.parse
import uuid
from pathlib import Path


class _DeadlineRaw(io.RawIOBase):
    def __init__(self, raw, sock, deadline):
        self.raw, self._sock, self.deadline = raw, sock, deadline
    def readable(self):
        return True
    def readinto(self, buffer):
        remaining = self.deadline-time.monotonic()
        if remaining <= 0:
            raise TimeoutError('HTTP headers/body exceeded total request deadline')
        self._sock.settimeout(remaining)
        return self.raw.readinto(buffer)
    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline
    def __getattr__(self, name):
        return getattr(self.sock, name)
    def sendall(self, data, flags=0):
        remaining = self.deadline-time.monotonic()
        if remaining <= 0:
            raise TimeoutError('HTTP request exceeded total request deadline')
        self.sock.settimeout(remaining)
        return self.sock.sendall(data, flags)
    def makefile(self, mode, *args, **kwargs):
        if mode != 'rb':
            raise ValueError('Only binary HTTP response reading is supported')
        return io.BufferedReader(_DeadlineRaw(self.sock.makefile('rb', buffering=0), self.sock, self.deadline))


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, deadline, **kwargs):
        self.deadline = deadline
        super().__init__(*args, **kwargs)
    def connect(self):
        self.timeout = max(.001,self.deadline-time.monotonic())
        super().connect()
        self.sock = _DeadlineSocket(self.sock,self.deadline)


class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, deadline, **kwargs):
        self.deadline = deadline
        super().__init__(*args, **kwargs)
    def connect(self):
        self.timeout = max(.001,self.deadline-time.monotonic())
        super().connect()
        self.sock = _DeadlineSocket(self.sock,self.deadline)


class APIError(RuntimeError):
    def __init__(self, status, body):
        self.status = status
        self.body = body
        super().__init__(f"ComfyUI HTTP {status}: {body}")


class Client:
    def __init__(self, base_url="http://127.0.0.1:8188", timeout=60):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, path, method="GET", body=None, content_type=None, binary=False, *, timeout=None, max_bytes=None):
        headers = {}
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            content_type = "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        target = urllib.parse.urlsplit(self.base_url + path)
        if target.scheme not in ('http', 'https') or not target.hostname or target.username:
            raise ValueError('ComfyUI URL must be an HTTP(S) URL without credentials')
        timeout = self.timeout if timeout is None else min(timeout, self.timeout)
        deadline = time.monotonic() + timeout
        connection_type = _DeadlineHTTPSConnection if target.scheme == 'https' else _DeadlineHTTPConnection
        connection = connection_type(target.hostname, target.port, timeout=timeout, deadline=deadline)
        try:
            connection.request(method, urllib.parse.urlunsplit(('', '', target.path or '/', target.query, '')),
                               body=body, headers=headers)
            response = connection.getresponse()
            data = self._read(response, deadline, max_bytes)
            if response.status >= 300:
                raise APIError(response.status, data.decode(errors='replace'))
        finally:
            connection.close()
        return data if binary else json.loads(data)

    @staticmethod
    def _read(response, deadline, max_bytes=None):
        chunks = []
        size = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('HTTP response exceeded total request deadline')
            # urllib's timeout normally bounds inactivity only. read1 performs a
            # single underlying read, allowing us to enforce the absolute budget
            # even if a peer trickles bytes indefinitely.
            try:
                response.fp.raw._sock.settimeout(remaining)
            except AttributeError:
                pass  # file-like test responses have no socket
            chunk = response.read1(65536)
            if not chunk:
                return b''.join(chunks)
            size += len(chunk)
            if max_bytes is not None and size > max_bytes:
                raise ValueError('ComfyUI response exceeds the size limit')
            chunks.append(chunk)

    def workflow(self, filename):
        return self.request("/userdata/" + urllib.parse.quote("workflows/" + filename, safe=""))

    def upload(self, path, task_id, index, *, namespace="comfy-workflow-api"):
        data = Path(path).read_bytes()
        png_size(data)
        return self._upload_input(data, task_id, f'{index}.png', 'image/png', namespace)

    def upload_media(self, data, task_id, filename, *, namespace):
        if not re.fullmatch(r'[0-9a-f]{64}\.(mp4|wav)', filename, re.ASCII):
            raise ValueError('Expected an H3 reference filename')
        content_type = 'video/mp4' if filename.endswith('.mp4') else 'audio/wav'
        return self._upload_input(data, task_id, filename, content_type, namespace)

    def _upload_input(self, data, task_id, filename, content_type, namespace):
        boundary = "comfy-workflow-" + uuid.uuid4().hex
        # ComfyUI uses this multipart field for image, audio and video files alike.
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{filename}"\r\n'
                 f'Content-Type: {content_type}\r\n\r\n'.encode(), data, b"\r\n"]
        for key, value in (("type", "input"), ("overwrite", "false"), ("subfolder", namespace + "/" + task_id)):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        parts.append(f"--{boundary}--\r\n".encode())
        result = self.request("/upload/image", "POST", b"".join(parts), f"multipart/form-data; boundary={boundary}")
        return "/".join(x for x in (result.get("subfolder"), result["name"]) if x)


def png_size(data):
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("Only PNG images are supported")
    return struct.unpack(">II", data[16:24])


def png_file_size(data):
    """Validate a complete PNG's chunk boundaries and checksums before returning its dimensions."""
    width, height = png_size(data)
    if not width or not height or struct.unpack_from('>I', data, 8)[0] != 13:
        raise ValueError('Invalid PNG header')
    view = memoryview(data)
    offset = 8
    has_pixels = False
    while offset + 12 <= len(data):
        length = struct.unpack_from('>I', data, offset)[0]
        kind = data[offset + 4:offset + 8]
        end = offset + 8 + length
        if end + 4 > len(data):
            break
        if crc32(view[offset + 4:end]) != struct.unpack_from('>I', data, end)[0]:
            raise ValueError('Corrupt PNG chunk')
        if kind == b'IDAT' and length:
            has_pixels = True
        if kind == b'IEND':
            if length or not has_pixels:
                raise ValueError('Invalid PNG end or missing image data')
            return width, height
        offset = end + 4
    raise ValueError('Incomplete PNG output')
