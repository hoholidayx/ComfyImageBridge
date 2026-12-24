"""Adapt the pinned Omni v0.2 8-step Edit graph to both UNI entry points."""
from ..image_contract import FAST
from ._edit import dimensions
from .contract import (
    CHATR, CHATR_TURBO_STRENGTH, CLIP_WEIGHT, DEFAULT_NEGATIVE_PROMPT, DEFAULT_REFERENCE_RESOLUTION, SAMPLING, VAE_WEIGHT,
)
from .pose import POSE_LOADER, POSE_NODE, POSE_REFERENCE_COUNT, POSE_WEIGHT
from .sampling import CHATR_FLUX_SHIFT, CHATR_SAMPLER

# Map upstream node IDs to the stable IDs used by Bridge receipts and progress.
IDS = {1: 'input_1', 2: 'rgba_1', 3: '453', 4: '454', 5: '474', 6: 'size',
       7: 'width', 8: 'height', 9: 'latent', 10: '451', 11: '479', 12: '469',
       13: '496', 14: '458', 15: 'decode', 16: 'save'}
WIDGETS = {
    3: ('clip_name', 'type', 'device'), 4: ('vae_name',),
    7: ('expression',), 8: ('expression',), 9: ('width', 'height', 'batch_size'),
    10: ('unet_name', 'weight_dtype'), 11: ('lora_name', 'strength_model'),
    12: ('device', 'dtype'), 13: ('max_shift', 'base_shift', 'width', 'height'),
    14: ('seed', 'control', 'steps', 'cfg', 'sampler_name', 'scheduler', 'denoise'),
}


def snapshot(ui, scoped_encoder=None):
    """Keep only executable UI structure. Never publish local prompts or filenames."""
    nodes = []
    for node in ui['nodes']:
        kind = node['type']
        if scoped_encoder and kind == scoped_encoder:
            kind = 'TextEncodeQwenImage21'
        widgets = node['widgets_values'] if node['id'] in WIDGETS else []
        if node['id'] == 14:
            widgets = [0, 'fixed', *widgets[2:]]
        sockets = [{'name': i['name'], 'type': i['type']} for i in node['inputs']]
        nodes.append({'id': node['id'], 'type': kind, 'mode': node.get('mode', 0), 'inputs': sockets,
                      'widgets_values': widgets})
    return {'nodes': nodes, 'links': ui['links']}


def build_prompt(workflow, uploaded, request, prefix):
    nodes = {n['id']: n for n in workflow['nodes']}
    # Fixed edit-template node. Resolve its bypass before exporting the API graph.
    graph = {POSE_NODE: {'class_type': POSE_LOADER, 'inputs': {
        'model': ['479', 0], 'lora_name': POSE_WEIGHT, 'strength_model': 1.0,
    }}}
    for key, node in nodes.items():
        args = dict(zip(WIDGETS.get(key, ()), node['widgets_values'], strict=True))
        graph[IDS[key]] = {'class_type': node['type'], 'inputs': args}
    for _, origin, slot, target, socket, _ in workflow['links']:
        name = nodes[target]['inputs'][socket]['name']
        graph[IDS[target]]['inputs'][name] = [IDS[origin], slot]

    sampler = graph['458']['inputs']
    flux = graph['496']['inputs']
    lora = graph['479']['inputs']
    cache = graph['469']['inputs']
    expected = SAMPLING[CHATR][request['preset']]
    fast = SAMPLING[CHATR][FAST]
    if (graph['458']['class_type'] != 'KSampler'
            or graph['496']['class_type'] != 'ModelSamplingFlux'
            or graph['469']['class_type'] != 'QwenImage21Cache'
            or graph['479']['class_type'] != 'LoraLoaderModelOnly'
            or graph['latent']['inputs']['batch_size'] != 1
            or graph['451']['inputs']['unet_name'] != 'qwen-image-2.1-omni-v0.2-INT8-ConvRot-comfy.safetensors'
            or graph['453']['inputs']['clip_name'] != CLIP_WEIGHT
            or graph['454']['inputs']['vae_name'] != VAE_WEIGHT
            or lora != {'model': ['451', 0], 'lora_name': 'chatrlabs-omni-turbo-v0.2-8step-fp32.safetensors',
                        'strength_model': CHATR_TURBO_STRENGTH}
            or cache != {'model': ['479', 0], 'device': 'auto', 'dtype': 'default'}
            or flux != {'model': ['469', 0], **CHATR_FLUX_SHIFT,
                        'width': ['width', 1], 'height': ['height', 1]}
            or sampler['model'] != ['496', 0] or sampler['latent_image'] != ['latent', 0]
            or sampler['positive'] != ['474', 0] or sampler['negative'] != ['474', 1]
            or (sampler['steps'], sampler['cfg']) != (fast['steps'], fast['cfg'])
            or any(sampler[k] != v for k, v in CHATR_SAMPLER.items())
            or any(request[k] != v for k, v in expected.items())):
        raise ValueError('Unsupported ChatR Omni v0.2 model, cache, LoRA or sampling configuration')
    sampler.pop('control')
    sampler.update(seed=request['seed'], steps=request['steps'], cfg=request['cfg'])
    pose_inputs = graph[POSE_NODE]['inputs']
    if not request['use_lora']:
        del graph['479']
        pose_inputs['model'] = ['451', 0]
    elif not uploaded:
        graph['479']['class_type'] = 'LoraLoaderBypassModelOnly'
    if request.get('pose_control') and len(uploaded) == POSE_REFERENCE_COUNT:
        cache['model'] = [POSE_NODE, 0]
    else:
        cache['model'] = pose_inputs['model']
        del graph[POSE_NODE]

    encoder = graph['474']['inputs']
    encoder.update(prompt=request['prompt'], negative_prompt=DEFAULT_NEGATIVE_PROMPT,
                   resolution=request.get('reference_resolution', DEFAULT_REFERENCE_RESOLUTION))
    if not uploaded:
        del graph['input_1'], graph['rgba_1'], encoder['images.image_1'], encoder['vae']
    for i, path in enumerate(uploaded, 1):
        source = f'input_{i}'
        graph[source] = {'class_type': 'LoadImage', 'inputs': {'image': path}}
        graph[f'rgba_{i}'] = {'class_type': 'JoinImageWithAlpha',
                              'inputs': {'image': [source, 0], 'alpha': [source, 1]}}
        encoder[f'images.image_{i}'] = [f'rgba_{i}', 0]

    size = request.get('output_size', {'mode': 'follow_image' if uploaded else 'explicit'})
    if size.get('mode', 'follow_image') != 'follow_image':
        del graph['size'], graph['width'], graph['height']
        flux['width'], flux['height'] = dimensions(graph, size)
    graph['latent']['inputs'].update(width=flux['width'], height=flux['height'])
    graph['save']['class_type'] = 'SaveImageAdvanced'
    graph['save']['inputs'].update({'filename_prefix': prefix, 'format': 'png',
                                    'format.bit_depth': '8-bit', 'format.input_color_space': 'sRGB'})
    return graph
