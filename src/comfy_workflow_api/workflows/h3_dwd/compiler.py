"""Compile the pinned single-first-frame FL2VA graph."""
from hashlib import sha256
from importlib.resources import files
import json

from ...storage import is_job_id
from ..video.graph import parse_resolution, render_grid, render_size, validate_input_path


workflow_id = 'h3-dwd-fl2va-v1'
output_namespace = 'video/comfy-bridge-dwd'
frames = 124
fps = 24
steps = 2
max_output_side = 1280


def snapshot():
    root = files(__package__)
    manifest = json.loads(root.joinpath('manifest.json').read_bytes())
    graph = root.joinpath('fl2va.json').read_bytes()
    if manifest['workflow'] != workflow_id or manifest['snapshot_sha256'] != sha256(graph).hexdigest():
        raise ValueError('H3 DWD snapshot integrity check failed')
    return manifest, json.loads(graph)


def dimensions_allowed(width, height):
    return min(width, height) >= render_grid and max(width, height) <= max_output_side and width % 2 == height % 2 == 0


def compile_graph(task_id, prompt, seed, first, resolution):
    if not is_job_id(task_id) or not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        raise ValueError('Invalid H3 DWD task ID or prompt')
    if type(seed) is not int or not 0 <= seed < 2**53:
        raise ValueError('Invalid H3 DWD seed')
    validate_input_path(first, '.png')
    width, height = parse_resolution(resolution)
    if not dimensions_allowed(width, height):
        raise ValueError('H3 DWD requires even output dimensions from 32 to 1280 pixels')
    render_width, render_height = render_size(width, height)
    _, graph = snapshot()
    graph['92']['inputs']['filename_prefix'] = f'{output_namespace}/{task_id}/clip'
    graph['129']['inputs']['noise_seed'] = seed
    graph['1000']['inputs']['image'] = first
    graph['1090']['inputs'].update(width=render_width, height=render_height)
    graph['136']['inputs'].update(prompt=prompt.strip(), width=render_width, height=render_height)
    graph['1160']['inputs'].update(width=width, height=height)
    return graph
