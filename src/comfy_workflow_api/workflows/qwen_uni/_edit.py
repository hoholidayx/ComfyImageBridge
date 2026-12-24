import copy
import math
from pathlib import Path

from ..image_contract import (
    ASPECT_RATIO_LABELS, ASPECT_RATIOS, DEFAULT_OUTPUT_SIDE, DIMENSION_MULTIPLE,
    MAX_OUTPUT_SIDE, MIN_OUTPUT_SIDE, valid_output_side,
)
from .contract import (
    CHATR, CHATR_TURBO_STRENGTH, CLIP_WEIGHT, DEFAULT_NEGATIVE_PROMPT, DEFAULT_REFERENCE_RESOLUTION, MAX_REFERENCES,
    VAE_WEIGHT,
)
from .sampling import CHATR_FLUX_SHIFT, NATIVE_SAMPLER

DEFAULT_MEGAPIXELS = 1


def parameters(workflow):
    definitions = {s['id']: s for s in workflow['definitions']['subgraphs']}
    supported = ('Image Edit (Qwen Image 2.1)', 'ChatR Omni 90K · 8-step test')
    parent = next(n for n in workflow['nodes'] if n['type'] in definitions and definitions[n['type']]['name'] in supported)
    names = [i['name'] for i in parent['inputs'] if 'widget' in i]
    defaults = dict(zip(names, parent['widgets_values'], strict=True))
    return (parent, definitions[parent['type']], defaults)

def validate_request(request):
    images = request.get('images')
    if not isinstance(images, list) or not 0 <= len(images) <= MAX_REFERENCES:
        raise ValueError(f'images must contain 0..{MAX_REFERENCES} PNG paths, in reference order')
    for path in images:
        if not Path(path).is_file():
            raise ValueError(f'Input file does not exist: {path}')
    resolution = request.get('reference_resolution', DEFAULT_REFERENCE_RESOLUTION)
    if type(resolution) is not int or not 0 <= resolution <= 4096 or resolution % DIMENSION_MULTIPLE:
        raise ValueError(f'reference_resolution must be 0..4096, divisible by {DIMENSION_MULTIPLE}')
    size = request.get('output_size', {'mode': 'follow_image'})
    if not isinstance(size, dict):
        raise ValueError('output_size must be an object')
    mode = size.get('mode', 'follow_image')
    if not images and mode == 'follow_image':
        raise ValueError('Text-to-image requires an explicit or aspect-ratio output size')
    fields = {'follow_image': {'mode'}, 'aspect_ratio': {'mode', 'aspect_ratio', 'megapixels', 'multiple'}, 'explicit': {'mode', 'width', 'height'}}
    if mode not in fields or set(size) - fields[mode]:
        raise ValueError('Invalid output size mode or fields')
    if mode == 'explicit':
        for axis in ('width', 'height'):
            if not valid_output_side(size.get(axis)):
                raise ValueError(f'{axis} must be {MIN_OUTPUT_SIDE}..{MAX_OUTPUT_SIDE}, divisible by {DIMENSION_MULTIPLE}')
    if mode == 'aspect_ratio':
        if size.get('aspect_ratio') not in ASPECT_RATIOS:
            raise ValueError(f'aspect_ratio must be one of {ASPECT_RATIOS}')
        mp = size.get('megapixels', DEFAULT_MEGAPIXELS)
        if isinstance(mp, bool) or not isinstance(mp, (int, float)) or (not math.isfinite(mp)) or (not 0.1 <= mp <= 4):
            raise ValueError('MVP megapixels must be 0.1..4')
        multiple = size.get('multiple', DIMENSION_MULTIPLE)
        if type(multiple) is not int or multiple not in (32, 64, 96, 128):
            raise ValueError('multiple must be 32, 64, 96 or 128')

def build_prompt(workflow, uploaded_images, request, prefix):
    """Flatten this workflow's subgraph using named widgets and graph links."""
    _, subgraph, values = parameters(workflow)
    values.update(prompt=request['prompt'], negative_prompt=DEFAULT_NEGATIVE_PROMPT, use_lora=request['use_lora'],
                  resolution=request.get('reference_resolution', DEFAULT_REFERENCE_RESOLUTION), seed=request['seed'],
                  steps=request['steps'], cfg=request['cfg'])
    size = request.get('output_size', {'mode': 'follow_image'})
    mode = size.get('mode', 'follow_image')
    values['switch'] = mode != 'follow_image'
    graph = {}
    image_refs = {}
    for index, image in enumerate(uploaded_images, 1):
        node_id = f'input_{index}'
        graph[node_id] = {'class_type': 'LoadImage', 'inputs': {'image': image}}
        image_refs[f'image_{index}'] = [node_id, 0]
    values['width'], values['height'] = dimensions(graph, size)
    internal = {n['id']: n for n in subgraph['nodes']}
    for node in internal.values():
        inputs = copy.deepcopy(node.get('widgets_values_named', {}))
        if node['type'] == 'ModelSamplingFlux':
            keys = ('max_shift', 'base_shift', 'width', 'height')
            inputs = dict(zip(keys, node['widgets_values'], strict=True))
        inputs.pop('control_after_generate', None)
        graph[str(node['id'])] = {'class_type': node['type'], 'inputs': inputs}
    output_ref = None
    for link in subgraph['links']:
        origin, target = (link['origin_id'], link['target_id'])
        if target == -20:
            output_ref = [str(origin), link['origin_slot']]
            continue
        target_input = internal[target]['inputs'][link['target_slot']]['name']
        if origin == -10:
            outer_input = subgraph['inputs'][link['origin_slot']]
            name = outer_input['name']
            if name.startswith('images.'):
                continue
            value = values[name]
        else:
            value = [str(origin), link['origin_slot']]
        graph[str(target)]['inputs'][target_input] = copy.deepcopy(value)
    encoder = next((str(n['id']) for n in internal.values() if n['type'] == 'TextEncodeQwenImage21'))
    for name, ref in image_refs.items():
        graph[encoder]['inputs']['images.' + name] = ref
    if output_ref is None:
        raise ValueError('Subgraph output not found')
    graph['save'] = {'class_type': 'SaveImageAdvanced', 'inputs': {'images': output_ref, 'filename_prefix': prefix, 'format': 'png', 'format.bit_depth': '8-bit', 'format.input_color_space': 'sRGB'}}
    sampler = graph['458']
    inputs = sampler['inputs']
    if sampler['class_type'] != 'KSampler' or any(inputs[key] != value for key, value in NATIVE_SAMPLER.items()):
        raise ValueError('Unsupported uni sampler; expected KSampler with Euler/simple and denoise 1')
    switch = graph['485']['inputs']
    if (switch['switch'] is not request['use_lora'] or switch['on_true'] != ['469', 0]
            or graph['469']['inputs']['model'] != ['479', 0] or graph['479']['inputs']['model'] != ['451', 0]
            or switch['on_false'] != ['495', 0] or graph['495']['inputs']['model'] != ['451', 0]
            or inputs['steps'] != request['steps'] or inputs['cfg'] != request['cfg']
            or inputs['negative'] != [encoder, 1] or graph[encoder]['inputs']['negative_prompt'] != DEFAULT_NEGATIVE_PROMPT):
        raise ValueError('Unsupported Qwen sampling or LoRA branch')
    if request['model'] == CHATR:
        flux = graph.get('496', {})
        lora = graph['479']['inputs']
        if (graph['451']['inputs']['unet_name'] != 'qwen-image-2.1-step90000-INT8-ConvRot-comfy.safetensors'
                or graph['453']['inputs']['clip_name'] != CLIP_WEIGHT
                or graph['454']['inputs']['vae_name'] != VAE_WEIGHT
                or lora['lora_name'] != 'chatrlabs-omni-turbo-8step-fp32.safetensors'
                or lora['strength_model'] != CHATR_TURBO_STRENGTH
                or flux.get('class_type') != 'ModelSamplingFlux'
                or flux['inputs'] != {'model': ['485', 0], **CHATR_FLUX_SHIFT,
                                      'width': values['width'], 'height': values['height']}
                or inputs['model'] != ['496', 0]):
            raise ValueError('Unsupported ChatR 90K model, LoRA or sampling configuration')
    elif ('496' in graph or inputs['model'] != ['485', 0]
          or graph['451']['inputs']['unet_name'] != 'qwen_image_2.1_int8_convrot.safetensors'):
        raise ValueError('Original UNI presets require the original snapshot')
    elif request['use_lora'] and graph['479']['inputs']['lora_name'] != 'p_q_image_2.1_6_steps_v0.2_comfyui_bf16.safetensors':
        raise ValueError('Unsupported fast LoRA; expected Pruna 6-step v0.2')
    return graph


def dimensions(graph, size):
    if size.get('mode') == 'aspect_ratio':
        ratio = size['aspect_ratio']
        graph['resolution'] = {'class_type': 'ResolutionSelector', 'inputs': {
            'aspect_ratio': f'{ratio} ({ASPECT_RATIO_LABELS[ratio]})',
            'megapixels': size.get('megapixels', DEFAULT_MEGAPIXELS),
            'multiple': size.get('multiple', DIMENSION_MULTIPLE),
        }}
        return (['resolution', 0], ['resolution', 1])
    else:
        return (size.get('width', DEFAULT_OUTPUT_SIDE), size.get('height', DEFAULT_OUTPUT_SIDE))
