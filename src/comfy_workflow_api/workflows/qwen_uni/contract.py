"""Fixed model and sampling choices shared by both Qwen workflows."""
import copy
from ...version import VERSION

CHATR = 'chatr-omni-90k'
QWEN = 'qwen-image-2.1'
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


def default_model(settings):
    config = settings.get('qwen_image', {})
    if 'default_model' in config:
        if 'default_preset' in config or config['default_model'] not in (CHATR, QWEN):
            raise ValueError(f'Set qwen_image.default_model to {CHATR} or {QWEN} and remove default_preset')
        return config['default_model']
    # Older installations used default_preset as a model rollback switch.
    legacy = config.get('default_preset', 'chatr')
    if legacy not in ('chatr', 'quality'):
        raise ValueError('Legacy qwen_image.default_preset must be chatr or quality')
    return CHATR if legacy == 'chatr' else QWEN


def select_preset(request, model):
    if 'preset' in request:
        return request['preset']
    # Legacy SDK controls can select a fixed preset within the chosen model only.
    if 'steps' in request:
        return next((name for name, values in SAMPLING[model].items()
                     if request['steps'] == values['steps']), None)
    if 'use_lora' in request:
        return 'fast' if request['use_lora'] else 'quality'
    return DEFAULT_PRESETS[model]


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
    preset = select_preset(request, model)
    if preset not in ('fast', 'quality'):
        raise ValueError(f'For {model}, use fast or quality. Select ChatR with model={CHATR}')
    fixed = SAMPLING[model][preset]
    if request.get('negative_prompt', '') != '':
        raise ValueError('Negative prompts are disabled')
    for key, value in fixed.items():
        if key not in request:
            continue
        valid_type = type(request[key]) is type(value) or (key == 'cfg' and type(request[key]) is float)
        if not valid_type or request[key] != value:
            raise ValueError(f'{model} {preset} requires {fixed["steps"]} steps, CFG {fixed["cfg"]}, '
                             f'use_lora={fixed["use_lora"]}')
    seed = request.get('seed', 0)
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError('seed must be an unsigned 64-bit integer; default is fixed 0, not random')
    request.update(model=model, preset=preset, **fixed, seed=seed, negative_prompt='')
    return request
