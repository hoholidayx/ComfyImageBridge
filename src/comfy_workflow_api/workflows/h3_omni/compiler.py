"""Compile the verified H3 hybrid graph shipped with this package."""
import hashlib
from importlib.resources import files
import json
import re

from ...storage import is_job_id
from ..video.timing import default_frames as frame_count
from ..video.graph import check_live, parse_resolution, floor_grid, validate_input_path

workflow_id = 'h3-omni-hybrid-v1'
output_namespace = 'video/comfy-bridge-omni'
default_dimensions = (768, 448)
default_resolution = '{}x{}'.format(*default_dimensions)


def normalize_resolution(payload, *, preserve_default=False):
    if 'resolution' not in payload:
        return {}
    width, height = parse_resolution(payload['resolution'])
    return {} if not preserve_default and (width, height) == default_dimensions else {'resolution': f'{width}x{height}'}


def dimensions_allowed(dimensions, limits):
    if limits is None:
        return dimensions == default_dimensions
    for axis, value in zip(('width', 'height'), dimensions, strict=True):
        minimum = limits[f'min_{axis}']
        if not minimum <= value <= limits[f'max_{axis}'] or (value - minimum) % limits[f'{axis}_step']:
            return False
    return True


def snapshot():
    root = files(__package__)
    manifest = json.loads(root.joinpath('manifest.json').read_bytes())
    content = root.joinpath('hybrid.json').read_bytes()
    if (manifest['workflow'] != workflow_id
            or hashlib.sha256(content).hexdigest() != manifest['snapshot_sha256']):
        raise ValueError('H3 Omni snapshot integrity check failed')
    return manifest, json.loads(content)


def compile_guided_graph(task_id, prompt, seed, first, last, references=(), *, resolution=default_resolution, length=frame_count, render_resolution=None):
    """Compile supplied frame guides and set the output dimensions for the dispatch receipt."""
    if not (is_job_id(task_id) and isinstance(prompt, str) and 0 < len(prompt.strip()) <= 8000
            and type(seed) is int and 0 <= seed < 2**53):
        raise ValueError('Invalid H3 Omni task ID, prompt or seed')
    for name in references:
        validate_input_path(name, '.png')
    _, graph = snapshot()
    graph['92']['inputs']['filename_prefix'] = f'{output_namespace}/{task_id}/clip'
    graph['129']['inputs']['noise_seed'] = seed
    inputs = graph['136']['inputs']
    inputs.update(prompt=prompt.strip(), length=length)
    width, height = parse_resolution(resolution)
    # H3 guide latents are patchified on a 32-pixel grid. Fit decoded frames to the delivery size.
    render_width, render_height = parse_resolution(render_resolution) if render_resolution else floor_grid(width, height)
    inputs['width'], inputs['height'] = render_width, render_height
    if (render_width, render_height) != (width, height):
        graph['1160'] = {'class_type': 'ImageScale', 'inputs': {
            'image': ['122', 0], 'upscale_method': 'bicubic', 'width': width, 'height': height, 'crop': 'center',
        }}
        graph['130']['inputs']['images'] = ['1160', 0]
    conditioning = ['136', 0]
    for path, loader, guide in ((first, '1090', '1100'), (last, '1091', '1101')):
        if path is None:
            del graph[loader], graph[guide]
            continue
        validate_input_path(path, '.png')
        graph[loader]['inputs']['image'] = path
        graph[guide]['inputs']['positive'] = conditioning
        conditioning = [guide, 0]
    graph['126']['inputs']['conditioning'] = conditioning
    return graph


def compile_graph(task_id, prompt, seed, first, last, *, resolution=default_resolution, length=frame_count, render_resolution=None):
    if first is None and last is None:
        raise ValueError('H3 Omni requires a first frame or a last frame')
    graph = compile_guided_graph(task_id, prompt, seed, first, last, resolution=resolution, length=length, render_resolution=render_resolution)
    if any(value.lstrip('0') != '1' for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)):
        raise ValueError('This H3 Omni workflow provides only <Picture 1>')
    graph['1000']['inputs']['image'] = first if first is not None else last
    return graph
