"""Fixed model and sampling choices shared by both Qwen workflows."""
import copy

from ..image_contract import FAST, MAX_PROMPT_LENGTH, PRESET_NAMES, QUALITY, SEED_LIMIT

CHATR = 'chatr-omni'
QWEN = 'qwen-image-2.1'
DEFAULT_MODEL = CHATR
CHATR_90K = '90k'
CHATR_V02 = 'v0.2'
CHATR_BACKENDS = (CHATR_90K, CHATR_V02)
TEXT_WORKFLOW = 'qwen-image-2.1-t2i'
EDIT_WORKFLOW = 'qwen-image-2.1-edit'
MAX_REFERENCES = 10
DEFAULT_REFERENCE_RESOLUTION = 1024
DEFAULT_NEGATIVE_PROMPT = ''
CLIP_WEIGHT = 'qwen3vl_8b_int8_convrot.safetensors'
VAE_WEIGHT = 'qwen_image_2.1_vae_bf16.safetensors'
CHATR_TURBO_STRENGTH = 1
DEFAULT_PRESETS = {CHATR: FAST, QWEN: QUALITY}
SAMPLING = {
    CHATR: {
        FAST: {'use_lora': True, 'steps': 8, 'cfg': 1},
        QUALITY: {'use_lora': False, 'steps': 35, 'cfg': 5},
    },
    QWEN: {
        FAST: {'use_lora': True, 'steps': 6, 'cfg': 1},
        QUALITY: {'use_lora': False, 'steps': 40, 'cfg': 1},
    },
}
PRESETS = dict.fromkeys((TEXT_WORKFLOW, EDIT_WORKFLOW), SAMPLING)


def chatr_backend(settings):
    backend = settings.get('qwen_image', {}).get('chatr_backend', CHATR_90K)
    if backend not in CHATR_BACKENDS:
        raise ValueError('Set qwen_image.chatr_backend to ' + ' or '.join(CHATR_BACKENDS))
    return backend


def default_model(settings):
    config = settings.get('qwen_image', {})
    unknown = set(config) - {'default_model', 'scoped_edit_miopen', 'chatr_backend', 'uni_default_preset'}
    if unknown:
        raise ValueError(f'Unknown qwen_image settings: {sorted(unknown)}')
    model = config.get('default_model', DEFAULT_MODEL)
    if model not in (CHATR, QWEN):
        raise ValueError(f'Set qwen_image.default_model to {CHATR} or {QWEN}')
    return model


def default_preset(model, settings=None):
    preset = DEFAULT_PRESETS[model]
    if model == QWEN:
        preset = (settings or {}).get('qwen_image', {}).get('uni_default_preset', preset)
        if preset not in PRESET_NAMES:
            raise ValueError('Set qwen_image.uni_default_preset to ' + ' or '.join(PRESET_NAMES))
    return preset


def normalize(request, workflow=None, *, settings=None):
    request = copy.deepcopy(request)
    if workflow is None:
        workflow = EDIT_WORKFLOW if request.get('images') else TEXT_WORKFLOW
    if workflow not in PRESETS:
        raise ValueError(f'Unknown workflow: {workflow}')
    model = request.get('model', DEFAULT_MODEL)
    if model not in (CHATR, QWEN):
        raise ValueError(f'Use model {CHATR} or {QWEN}')
    prompt = request.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('prompt must be a nonempty string')
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise ValueError(f'prompt exceeds {MAX_PROMPT_LENGTH} characters; never truncated')
    allowed = {'model', 'preset', 'prompt', 'images', 'seed', 'reference_resolution', 'output_size'}
    if set(request) - allowed:
        raise ValueError(f'Unknown request parameters: {set(request) - allowed}')
    preset = request['preset'] if 'preset' in request else default_preset(model, settings)
    if preset not in PRESET_NAMES:
        raise ValueError('Use preset ' + ' or '.join(PRESET_NAMES))
    seed = request.get('seed', 0)
    if type(seed) is not int or not 0 <= seed < SEED_LIMIT:
        raise ValueError('seed must be an unsigned 64-bit integer; default is fixed 0, not random')
    request.update(model=model, preset=preset, **SAMPLING[model][preset], seed=seed,
                   negative_prompt=DEFAULT_NEGATIVE_PROMPT)
    return request
