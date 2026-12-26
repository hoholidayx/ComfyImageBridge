"""Video graph dimensions, staged paths and ComfyUI capability validation."""
from pathlib import PurePosixPath
import re
from urllib.parse import quote


hd_short_edge = 720
render_grid = 32
max_output_side = 1280
max_output_pixels = hd_short_edge * 1280
input_loaders = {'LoadImage': 'image', 'LoadVideo': 'file', 'LoadAudio': 'audio'}
weight_choices = {'UNETLoader': {'unet_name'}, 'VAELoader': {'vae_name'}, 'CLIPLoader': {'clip_name'},
                  'Load LakonLab Adapter': {'adapter_name'}}


def parse_resolution(value):
    match = re.fullmatch(r'\s*([0-9]{1,9})\s*[xX×]\s*([0-9]{1,9})\s*', value) if isinstance(value, str) else None
    if match:
        width, height = map(int, match.groups())
        if width > 0 and height > 0:
            return width, height
    raise ValueError('Video resolution must be a positive integer width and height, such as 768x448')


def floor_grid(width, height):
    # Historical calibration rows describe output sizes rendered on the lower grid.
    return tuple(side // render_grid * render_grid for side in (width, height))


def render_size(width, height):
    if min(width, height) < hd_short_edge:
        return floor_grid(width, height)
    return tuple((side + render_grid - 1) // render_grid * render_grid for side in (width, height))


def output_size_allowed(size):
    return (min(size) >= render_grid and size[0] * size[1] <= max_output_pixels
            and all(side % 2 == 0 for side in size))


def measured_size_allowed(size):
    # Calibration records can describe the internal grid, e.g. 736x1280.
    return min(size) >= render_grid and all(side % 2 == 0 for side in size)


def validate_input_path(name, suffix):
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or str(path) != name or path.suffix != suffix:
        raise ValueError(f'Expected a relative ComfyUI {suffix} input filename')


def check_live(client, graph):
    """Check live node inputs and loader weights without submitting a prompt."""
    schemas = {
        node: client.request('/object_info/' + quote(node, safe=''), timeout=3).get(node)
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
        schema = schemas[node_type]
        if schema is None:
            raise ValueError(f'{node_type} is unavailable on this ComfyUI instance')
        inputs = schema['input']
        if set(inputs.get('required', {})) - values.keys():
            raise ValueError(f'{node_type} has missing required inputs')
        specs = input_specs(inputs)
        for key, value in values.items():
            spec = spec_for(specs, key, values)
            if spec is None:
                raise ValueError(f'{node_type}.{key} is unavailable')
            kind = spec[0]
            if node_type in ('MiniMaxH3ReferenceToVideo', 'MiniMaxH3ImageToVideo') and key in ('width', 'height', 'length'):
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
            if ((key in weight_choices.get(node_type, ()) and not isinstance(choices, list))
                    or (isinstance(choices, list) and value not in choices)):
                raise ValueError(f'{node_type}.{key} is unavailable on this ComfyUI instance')
