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


def snapshot():
    root = files(__package__)
    manifest = json.loads(root.joinpath('manifest.json').read_bytes())
    content = root.joinpath('hybrid.json').read_bytes()
    if (manifest['workflow'] != workflow_id
            or hashlib.sha256(content).hexdigest() != manifest['snapshot_sha256']):
        raise ValueError('H3 Omni snapshot integrity check failed')
    return manifest, json.loads(content)


def compile_graph(task_id, prompt, seed, first, last):
    if not (is_job_id(task_id) and isinstance(prompt, str) and 0 < len(prompt.strip()) <= 8000
            and type(seed) is int and 0 <= seed < 2**53):
        raise ValueError('Invalid H3 Omni task ID, prompt or seed')
    if any(value.lstrip('0') != '1' for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)):
        raise ValueError('This H3 Omni workflow provides only <Picture 1>')
    for name in (first, last):
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or str(path) != name or path.suffix != '.png':
            raise ValueError('Expected a relative ComfyUI PNG input filename')
    _, graph = snapshot()
    graph['92']['inputs']['filename_prefix'] = f'{output_namespace}/{task_id}/clip'
    graph['129']['inputs']['noise_seed'] = seed
    graph['136']['inputs']['prompt'] = prompt.strip()
    graph['1000']['inputs']['image'] = graph['1090']['inputs']['image'] = first
    graph['1091']['inputs']['image'] = last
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
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and type(value[1]) is int:
                outputs = schemas[graph[value[0]]['class_type']]['output']
                if not 0 <= value[1] < len(outputs) or kind not in (outputs[value[1]], '*'):
                    raise ValueError(f'{node_type}.{key} has an incompatible input link')
                continue
            if node_type == 'LoadImage' and key == 'image':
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
