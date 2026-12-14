"""Stable generation presets shared by the SDK and MCP service."""
import copy
from ...version import VERSION

DEFAULT_PRESET = 'chatr'

SAMPLING = {
    'chatr': {'use_lora': True, 'steps': 8},
    'fast': {'use_lora': True, 'steps': 6},
    'quality': {'use_lora': False, 'steps': 40},
}
PRESETS = dict.fromkeys(('qwen-image-2.1-t2i', 'qwen-image-2.1-edit'), SAMPLING)
MAX_PROMPT_LENGTH = 8000


def default_preset(settings):
    return settings.get('qwen_image', {}).get('default_preset', DEFAULT_PRESET)


def select_preset(request, default=DEFAULT_PRESET):
    if 'preset' in request:
        return request['preset']
    # Preserve pre-ChatR SDK requests that selected a fixed profile with legacy controls.
    if 'steps' in request:
        return {6: 'fast', 40: 'quality', 8: 'chatr'}.get(request['steps']) if type(request['steps']) is int else None
    if 'use_lora' in request:
        return 'fast' if request['use_lora'] else 'quality'
    return default


def normalize(request, workflow=None):
    request = copy.deepcopy(request)
    if workflow is None:
        workflow = 'qwen-image-2.1-edit' if request.get('images') else 'qwen-image-2.1-t2i'
    if workflow not in PRESETS:
        raise ValueError(f'Unknown workflow: {workflow}')
    presets = PRESETS[workflow]
    prompt = request.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('prompt must be a nonempty string')
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise ValueError('prompt exceeds 8000 characters; never truncated')
    preset = select_preset(request)
    if not isinstance(preset, str) or preset not in presets:
        raise ValueError('Use chatr (8 steps), fast (6 steps) or quality (40 steps)')
    if request.get('negative_prompt', '') != '' or isinstance(request.get('cfg'), bool) or request.get('cfg', 1) != 1:
        raise ValueError('CFG is fixed at 1 and negative prompts are disabled: non-1 CFG with this pipeline/LoRA was unstable in user tests')
    for key, value in presets[preset].items():
        if key in request and (type(request[key]) is not type(value) or request[key] != value):
            raise ValueError(f'For {workflow}, use chatr (LoRA, 8 steps), fast (LoRA, 6 steps) or quality (no LoRA, {presets["quality"]["steps"]} steps); arbitrary combinations are disabled due to poor tested results')
    seed = request.get('seed', 0)
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError('seed must be an unsigned 64-bit integer; default is fixed 0, not random')
    request.update(preset=preset, **presets[preset], seed=seed, cfg=1, negative_prompt='')
    return request
