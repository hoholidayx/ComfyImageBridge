"""Compile the verified H3 hybrid graph shipped with this package."""
import hashlib
from importlib.resources import files
import json
from pathlib import PurePosixPath
import re
from urllib.parse import quote

from ...storage import is_job_id

workflow_id = 'h3-omni-hybrid-v1'
output_namespace = 'video/comfy-bridge-omni'
default_dimensions = (768, 448)
default_resolution = '{}x{}'.format(*default_dimensions)
max_output_side = 1280
frame_count = 124
render_grid = 32
input_loaders = {'LoadImage': 'image', 'LoadVideo': 'file', 'LoadAudio': 'audio'}


def parse_resolution(value):
    match = re.fullmatch(r'\s*([0-9]{1,9})\s*[xX×]\s*([0-9]{1,9})\s*', value) if isinstance(value, str) else None
    if match:
        width, height = map(int, match.groups())
        if width > 0 and height > 0:
            return width, height
    raise ValueError('H3 Omni resolution must be a positive integer width and height, such as 768x448')


def normalize_resolution(payload, *, preserve_default=False):
    if 'resolution' not in payload:
        return {}
    width, height = parse_resolution(payload['resolution'])
    return {} if not preserve_default and (width, height) == default_dimensions else {'resolution': f'{width}x{height}'}


def render_size(width, height):
    return tuple(side // render_grid * render_grid for side in (width, height))


def video_only(graph):
    del graph['130']['inputs']['audio'], graph['121']
    return graph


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


def validate_input_path(name, suffix):
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or str(path) != name or path.suffix != suffix:
        raise ValueError(f'Expected a relative ComfyUI {suffix} input filename')


def compile_guided_graph(task_id, prompt, seed, first, last, references=(), *, resolution=default_resolution):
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
    inputs['prompt'] = prompt.strip()
    width, height = parse_resolution(resolution)
    # H3 guide latents are patchified on a 32-pixel grid. Fit decoded frames to the delivery size.
    render_width, render_height = render_size(width, height)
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


def compile_graph(task_id, prompt, seed, first, last, *, resolution=default_resolution):
    if first is None and last is None:
        raise ValueError('H3 Omni requires a first frame or a last frame')
    graph = compile_guided_graph(task_id, prompt, seed, first, last, resolution=resolution)
    if any(value.lstrip('0') != '1' for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)):
        raise ValueError('This H3 Omni workflow provides only <Picture 1>')
    graph['1000']['inputs']['image'] = first if first is not None else last
    return graph


def check_live(client, graph):
    """Check live node inputs and loader weights without submitting a prompt."""
    schemas = {
        node: client.request('/object_info/' + quote(node, safe=''), timeout=3)[node]
        for node in sorted({item['class_type'] for item in graph.values()})
    }

    def spec_for(inputs, name, values):
        if name in inputs:
            return inputs[name]
        head, _, tail = name.partition('.')
        if not tail or head not in inputs:
            return None
        kind, detail = inputs[head]
        if kind == 'COMFY_AUTOGROW_V3':
            template = detail['template']
            prefix = template['prefix']
            if tail.startswith(prefix) and tail[len(prefix):].isdigit() and int(tail[len(prefix):]) < template['max']:
                return next(iter(input_specs(template['input']).values()))
        if kind == 'COMFY_DYNAMICCOMBO_V3':
            option = next((item for item in detail['options'] if item['key'] == values.get(head)), None)
            if option is not None:
                return spec_for(input_specs(option['inputs']), tail,
                                {key[len(head)+1:]: value for key, value in values.items() if key.startswith(head + '.')})
        return None

    def input_specs(inputs):
        return {key: value for group in ('required', 'optional') for key, value in inputs.get(group, {}).items()}

    for node in graph.values():
        node_type = node['class_type']
        values = node['inputs']
        inputs = schemas[node_type]['input']
        if set(inputs.get('required', {})) - values.keys():
            raise ValueError(f'{node_type} has missing required inputs')
        specs = input_specs(inputs)
        for key, value in values.items():
            spec = spec_for(specs, key, values)
            if spec is None:
                raise ValueError(f'{node_type}.{key} is unavailable')
            kind = spec[0]
            if node_type == 'MiniMaxH3ReferenceToVideo' and key in ('width', 'height', 'length'):
                bounds = spec[1] if len(spec) > 1 else {}
                if (kind != 'INT' or type(value) is not int or not isinstance(bounds, dict)
                        or value < bounds.get('min', value) or value > bounds.get('max', value)):
                    raise ValueError(f'{node_type}.{key} is outside the live integer bounds')
                continue
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and type(value[1]) is int:
                outputs = schemas[graph[value[0]]['class_type']]['output']
                if not 0 <= value[1] < len(outputs) or kind not in (outputs[value[1]], '*'):
                    raise ValueError(f'{node_type}.{key} has an incompatible input link')
                continue
            # Upload-backed choices are populated only after the graph passes preflight.
            if input_loaders.get(node_type) == key:
                if not isinstance(value, str) or (not isinstance(kind, list) and kind not in ('STRING', 'COMBO')):
                    raise ValueError(f'{node_type}.{key} does not accept an uploaded filename')
                continue
            if isinstance(kind, list):
                choices = kind
            elif kind == 'COMFY_DYNAMICCOMBO_V3':
                choices = [option['key'] for option in spec[1]['options']]
            else:
                choices = spec[1].get('options') if len(spec) > 1 and isinstance(spec[1], dict) else None
            if ((node_type in ('UNETLoader', 'VAELoader', 'CLIPLoader')
                 and key in ('unet_name', 'vae_name', 'clip_name') and not isinstance(choices, list))
                    or (isinstance(choices, list) and value not in choices)):
                raise ValueError(f'{node_type}.{key} is unavailable on this ComfyUI instance')
