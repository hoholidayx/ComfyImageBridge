"""Compile the versioned MiniMax H3 Image execution graph for text and ordered edits."""
import copy
import hashlib
import json
import secrets
from pathlib import Path

from ...backend import BackendUnavailable
from ...client import png_size
from ..image_contract import MAX_PROMPT_LENGTH, PRESET_NAMES, SEED_BITS, SEED_LIMIT
from . import DEFAULT_PRESET, MODEL, check_budget


class H3ImageUnavailable(BackendUnavailable):
    """The target instance lacks a required H3 Image asset or conditioning input."""


def read_snapshot():
    content = Path(__file__).with_name('graph.json').read_bytes()
    return json.loads(content), {'source': MODEL, 'sha256': hashlib.sha256(content).hexdigest()}


def prepare(request, config, *, choose_seed=True):
    if not config['enabled']:
        raise BackendUnavailable('MiniMax H3 Image is disabled')
    if set(request) - {'images', 'prompt', 'output_size', 'preset', 'seed'}:
        raise ValueError('Unsupported H3 Image parameters')
    prompt = request.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_LENGTH:
        raise ValueError('Invalid H3 Image prompt')
    if request.get('preset', DEFAULT_PRESET) not in PRESET_NAMES:
        raise ValueError('Invalid H3 Image preset')
    refs = []
    for path in request.get('images', []):
        with Path(path).open('rb') as image:
            refs.append(png_size(image.read(24)))
    size = check_budget(config, request.get('output_size', {'mode': 'follow_image'}), refs)
    seed = request.get('seed')
    if seed is None and choose_seed:
        seed = secrets.randbits(SEED_BITS)
    if seed is not None and (type(seed) is not int or not 0 <= seed < SEED_LIMIT):
        raise ValueError('H3 Image seed must be an unsigned 64-bit integer')
    return {**request, 'output_size': size, 'seed': seed}


def compile_graph(workflow, snapshot, request, uploaded=None, prefix='comfy-workflow-api/preview/image'):
    graph = copy.deepcopy(snapshot)
    conditioning = graph['encode']['inputs']
    size = request['output_size']
    conditioning.update(prompt=request['prompt'], width=size['width'], height=size['height'])
    count = len(request.get('images', []))
    if uploaded is None:
        uploaded = [f'unsubmitted/{i}.png' for i in range(1, count+1)]
    if len(uploaded) != count:
        raise ValueError('Uploaded H3 Image reference count differs from the request')
    for index, path in enumerate(uploaded, 1):
        node = f'ref_{index}'
        graph[node] = {'class_type': 'LoadImage', 'inputs': {'image': path}}
        conditioning[f'images.image_{index}'] = [node, 0]
    graph['sample']['inputs']['seed'] = request['seed']
    graph['save']['inputs']['filename_prefix'] = prefix
    return graph


def check_nodes(client, graph, count):
    """Check the running instance's local loaders and ordered conditioning slots before upload."""
    try:
        for node in ('model', 'clip', 'vae'):
            kind = graph[node]['class_type']
            inputs = client.request('/object_info/' + kind)[kind]['input']
            fields = {**inputs.get('optional', {}), **inputs['required']}
            for key, value in graph[node]['inputs'].items():
                field = fields[key]
                choices = field[0] if isinstance(field[0], list) else field[1]['options']
                if not isinstance(choices, list) or value not in choices:
                    raise ValueError(f'{kind} does not offer the configured {key}')
        kind = graph['encode']['class_type']
        inputs = client.request('/object_info/' + kind)[kind]['input']
        slots = inputs['optional']['images'][1]['template']
        if (not isinstance(slots, dict) or slots.get('prefix') != 'image_'
                or not slots.get('min', 0) <= count <= slots['max'] or 'vae' not in inputs['optional']):
            raise ValueError('Missing H3 Image reference slots or VAE input')
    except (OSError, RuntimeError, AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise H3ImageUnavailable(f'H3 Image backend unavailable: {exc}') from exc


def sampling_configuration(graph, request):
    node = graph['sample']
    return {'preset': 'native', 'sampler_class': node['class_type'], 'use_lora': False,
            **{k: node['inputs'][k] for k in ('seed', 'steps', 'cfg', 'sampler_name', 'scheduler', 'denoise')}}
