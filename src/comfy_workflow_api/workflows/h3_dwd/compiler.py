"""Compile the pinned FL2VA graph."""
from copy import deepcopy
from functools import cache
from hashlib import sha256
from importlib.resources import files
import json

from ...storage import is_job_id
from ..video.timing import default_frames as frames, fps
from ..video.graph import output_size_allowed, parse_resolution, render_size, validate_input_path


workflow_id = 'h3-dwd-fl2va-v1'
output_namespace = 'video/comfy-bridge-dwd'
steps = 2
guide_fields = {'first_frame': 'first_png', 'last_frame': 'last_png'}


@cache
def _snapshot():
    root = files(__package__)
    manifest = json.loads(root.joinpath('manifest.json').read_bytes())
    graph = root.joinpath('fl2va.json').read_bytes()
    if manifest['workflow'] != workflow_id or manifest['snapshot_sha256'] != sha256(graph).hexdigest():
        raise ValueError('H3 DWD snapshot integrity check failed')
    return manifest, json.loads(graph)


def snapshot():
    return deepcopy(_snapshot())


def compile_graph(task_id, prompt, seed, first, resolution, *, last=None, generate_audio=True, length=frames, render_resolution=None):
    if not is_job_id(task_id) or not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        raise ValueError('Invalid H3 DWD task ID or prompt')
    if type(seed) is not int or not 0 <= seed < 2**53:
        raise ValueError('Invalid H3 DWD seed')
    if first is None and last is None:
        raise ValueError('H3 DWD requires a first frame or a last frame')
    width, height = parse_resolution(resolution)
    if not output_size_allowed((width, height)):
        raise ValueError('H3 DWD requires even output dimensions of at least 32 per side and up to 921600 pixels')
    render_width, render_height = parse_resolution(render_resolution) if render_resolution else render_size(width, height)
    _, graph = snapshot()
    graph['92']['inputs']['filename_prefix'] = f'{output_namespace}/{task_id}/clip'
    graph['129']['inputs']['noise_seed'] = seed
    conditioning = graph['136']['inputs']
    for field, loader, path in (('first_frame', '1000', first), ('last_frame', '1001', last)):
        if path is None:
            del graph[loader], conditioning[field]
        else:
            validate_input_path(path, '.png')
            graph[loader]['inputs']['image'] = path
    if first is None:
        del graph['1090']
    else:
        graph['1090']['inputs'].update(width=render_width, height=render_height)
    if not generate_audio:
        del graph['120'], graph['121'], graph['130']['inputs']['audio']
    conditioning.update(length=length, prompt=prompt.strip(), width=render_width, height=render_height)
    graph['1160']['inputs'].update(width=width, height=height)
    return graph
