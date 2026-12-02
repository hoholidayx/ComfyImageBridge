"""Paths, synthetic images and two ComfyUI substitutes shared by offline tests."""
from pathlib import Path
import struct
import zlib

from comfy_workflow_api import APIError


ROOT = Path(__file__).resolve().parents[2]
ROBOT = (ROOT / 'examples/robot.png').read_bytes()
PALETTE = (ROOT / 'examples/palette.png').read_bytes()


def png_chunk(kind, payload):
    return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))


def grayscale_png(width, height, *, pixels=None, compressed=None, interlace=0):
    header = struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, interlace)
    if compressed is None:
        compressed = zlib.compress(bytes((width + 1) * height) if pixels is None else pixels)
    middle = len(compressed) // 2
    return (b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', header) + png_chunk(b'IDAT', compressed[:middle])
            + png_chunk(b'IDAT', compressed[middle:]) + png_chunk(b'IEND', b''))


class FakeComfyUI:
    base_url = 'http://127.0.0.1:8188'

    def __init__(self):
        self.posts = []
        self.uploads = []
        self.histories = {}
        self.lost_ack = False
        self.downloads = 0
        self.download_error = None

    def upload(self, path, task_id, index):
        self.uploads.append(Path(path).read_bytes())
        return f'comfy-workflow-api/{task_id}/{index}.png'

    def request(self, path, method='GET', body=None, **kwargs):
        if path == '/prompt':
            self.posts.append(body)
            if self.lost_ack:
                raise TimeoutError('Synthetic lost acknowledgement')
            return {'prompt_id': body['prompt_id']}
        if path.startswith('/history/'):
            prompt_id = path.split('/')[-1]
            return {prompt_id: self.histories[prompt_id]} if prompt_id in self.histories else {}
        if path == '/queue':
            pending = [[0, post['prompt_id']] for post in self.posts if post['prompt_id'] not in self.histories]
            return {'queue_running': [], 'queue_pending': pending}
        if path.startswith('/view?'):
            self.downloads += 1
            if self.download_error:
                raise self.download_error
            return ROBOT
        raise AssertionError(path)

    def complete(self, with_output=True, *, prompt_id=None):
        prompt_id = prompt_id or self.posts[-1]['prompt_id']
        outputs = {'save': {'images': [{'filename': 'robot.png', 'subfolder': '', 'type': 'output'}]}}
        self.histories[prompt_id] = {
            'status': {'completed': True, 'status_str': 'success'},
            'outputs': outputs if with_output else {},
        }


class FakeClient:
    base_url = "http://127.0.0.1:8188"

    def __init__(self):
        self.posts = 0
        self.prompt_id = None
        self.lost = False
        self.reject = False
        self.complete = False

    def upload(self, path, task_id, index):
        return f'comfy-workflow-api/{task_id}/{index}.png'

    def request(self, path, method="GET", body=None, **kwargs):
        if path == "/prompt":
            self.posts += 1
            if self.reject:
                raise APIError(400, "invalid graph")
            self.prompt_id = body["prompt_id"]
            if self.lost:
                raise TimeoutError("Response lost after acceptance")
            return {"prompt_id": self.prompt_id, "node_errors": {}}
        if path.startswith("/history/"):
            return {self.prompt_id: {"status": {"completed": True, "status_str": "success"},
                "outputs": {"save": {"images": [{"filename": "test.png", "subfolder": "", "type": "output"}]}}}} if self.complete else {}
        if path == "/queue":
            return {"queue_running": [], "queue_pending": [[0, self.prompt_id]] if self.prompt_id else []}
        if path.startswith("/view?"):
            return (ROOT / "examples/robot.png").read_bytes()
        raise AssertionError(path)
