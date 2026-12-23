"""Fixed model and sampling choices shared by both Qwen workflows."""
import copy

CHATR = 'chatr-omni'
QWEN = 'qwen-image-2.1'
CHATR_BACKENDS = ('90k', 'v0.2')
DEFAULT_PRESETS = {CHATR: 'fast', QWEN: 'quality'}
SAMPLING = {
    CHATR: {
        'fast': {'use_lora': True, 'steps': 8, 'cfg': 1},
        'quality': {'use_lora': False, 'steps': 35, 'cfg': 5},
    },
    QWEN: {
        'fast': {'use_lora': True, 'steps': 6, 'cfg': 1},
        'quality': {'use_lora': False, 'steps': 40, 'cfg': 1},
    },
}
PRESETS = dict.fromkeys(('qwen-image-2.1-t2i', 'qwen-image-2.1-edit'), SAMPLING)
MAX_PROMPT_LENGTH = 8000


def chatr_backend(settings):
    backend = settings.get('qwen_image', {}).get('chatr_backend', '90k')
    if backend not in CHATR_BACKENDS:
        raise ValueError('Set qwen_image.chatr_backend to 90k or v0.2')
    return backend


def default_model(settings):
    config = settings.get('qwen_image', {})
    unknown = set(config) - {'default_model', 'scoped_edit_miopen', 'chatr_backend'}
    if unknown:
        raise ValueError(f'Unknown qwen_image settings: {sorted(unknown)}')
    model = config.get('default_model', CHATR)
    if model not in (CHATR, QWEN):
        raise ValueError(f'Set qwen_image.default_model to {CHATR} or {QWEN}')
    return model


def normalize(request, workflow=None):
    request = copy.deepcopy(request)
    if workflow is None:
        workflow = 'qwen-image-2.1-edit' if request.get('images') else 'qwen-image-2.1-t2i'
    if workflow not in PRESETS:
        raise ValueError(f'Unknown workflow: {workflow}')
    model = request.get('model', CHATR)
    if model not in (CHATR, QWEN):
        raise ValueError(f'Use model {CHATR} or {QWEN}')
    prompt = request.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('prompt must be a nonempty string')
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise ValueError('prompt exceeds 8000 characters; never truncated')
    allowed = {'model', 'preset', 'prompt', 'images', 'seed', 'reference_resolution', 'output_size'}
    if set(request) - allowed:
        raise ValueError(f'Unknown request parameters: {set(request) - allowed}')
    preset = request.get('preset', DEFAULT_PRESETS[model])
    if preset not in ('fast', 'quality'):
        raise ValueError('Use preset fast or quality')
    seed = request.get('seed', 0)
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError('seed must be an unsigned 64-bit integer; default is fixed 0, not random')
    request.update(model=model, preset=preset, **SAMPLING[model][preset], seed=seed, negative_prompt='')
    return request
