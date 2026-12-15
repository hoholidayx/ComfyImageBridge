"""Validate image jobs and expose the reference media limits to protocol adapters."""
import hashlib
import re
import uuid

from ...client import png_size
from .. import h3_image
from ..qwen_uni.contract import CHATR, QWEN, DEFAULT_PRESETS, MAX_PROMPT_LENGTH


MAX_IMAGES = 10
MAX_IMAGE_BYTES = 20 * 1024**2
MAX_IMAGE_TOTAL_BYTES = 32 * 1024**2
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 32_000_000
UINT64 = 2**64
RATIOS = frozenset(('1:1', '2:3', '3:2', '3:4', '4:3', '9:16', '16:9', '21:9'))


class ImageJobError(RuntimeError):
    """A stable service error whose text is safe to return to the caller."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def canonical_task_id(value):
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise ImageJobError('invalid_request', 'Use a canonical UUID for the request or task ID')


def _output_size(size, edit):
    if size == 'auto':
        return {'mode': 'follow_image'} if edit else {'mode': 'explicit', 'width': 1024, 'height': 1024}
    if isinstance(size, str):
        if size in RATIOS:
            return {'mode': 'aspect_ratio', 'aspect_ratio': size}
        match = re.fullmatch(r'([0-9]{2,4})x([0-9]{2,4})', size)
        if match:
            width, height = map(int, match.groups())
            if all(64 <= axis <= 2048 and axis % 32 == 0 for axis in (width, height)):
                return {'mode': 'explicit', 'width': width, 'height': height}
    raise ImageJobError('invalid_request', 'Size must be auto, a supported ratio, or aligned width x height')


def _image_hashes(images, maximum):
    if len(images) > maximum:
        raise ImageJobError('invalid_request', f'Received {len(images)} reference images, limit {maximum}')
    total = 0
    hashes = []
    for data in images:
        if not isinstance(data, bytes) or len(data) > MAX_IMAGE_BYTES:
            raise ImageJobError('invalid_request', 'Each reference must be PNG bytes of at most 20 MiB')
        total += len(data)
        if total > MAX_IMAGE_TOTAL_BYTES:
            raise ImageJobError('invalid_request', 'References exceed 32 MiB in total')
        try:
            width, height = png_size(data)
        except ValueError as exc:
            raise ImageJobError('invalid_request', 'Each reference must be a PNG') from exc
        if not (0 < width <= MAX_IMAGE_SIDE and 0 < height <= MAX_IMAGE_SIDE
                and width * height <= MAX_IMAGE_PIXELS):
            raise ImageJobError('invalid_request', 'Reference image dimensions exceed supported limits')
        hashes.append(hashlib.sha256(data).hexdigest())
    return hashes


def normalize_request(prompt, preset, size, seed, images, model=CHATR):
    if model in (CHATR, QWEN):
        workflow = 'qwen-image-2.1-edit' if images else 'qwen-image-2.1-t2i'
    elif model == h3_image.MODEL:
        workflow = model
    else:
        raise ImageJobError('model_not_found', 'Unknown image model')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_LENGTH:
        raise ImageJobError('invalid_request', f'Prompt must contain 1–{MAX_PROMPT_LENGTH} characters')
    if preset is None:
        preset = DEFAULT_PRESETS.get(model, 'quality')
    choices = ('fast', 'quality')
    if not isinstance(preset, str) or preset not in choices:
        raise ImageJobError('invalid_request', 'Preset must be one of ' + ', '.join(choices))
    if seed is not None and (not isinstance(seed, str) or not re.fullmatch(r'[0-9]{1,20}', seed)
                             or int(seed) >= UINT64):
        raise ImageJobError('invalid_request', 'Seed must be a decimal unsigned 64-bit integer string')
    maximum = h3_image.MAX_REFERENCES if model == h3_image.MODEL else MAX_IMAGES
    payload = {'workflow': workflow, 'prompt': prompt, 'preset': preset,
               'output_size': _output_size(size, bool(images)),
               'seed': str(int(seed)) if seed is not None else None, 'image_hashes': _image_hashes(images, maximum)}
    # H3 already encodes its model in the workflow. Preserve its existing replay fingerprints.
    if model != h3_image.MODEL:
        payload['model'] = model
    return payload


def replay_candidates(payload, model, preset):
    """Match omitted selectors across defaults without changing a saved job's execution."""
    # OpenAI's original quality is also hashed separately, so auto cannot match low/high.
    tiers = ('fast', 'quality') if preset is None else (preset,)
    if payload['workflow'] == h3_image.MODEL:
        for tier in tiers:
            yield {**payload, 'preset': tier}
        return

    models = (model,) if model is not None else DEFAULT_PRESETS
    for candidate in models:
        for tier in tiers:
            yield {**payload, 'model': candidate, 'preset': tier}

    # Before model selection, Qwen fingerprints contained only the preset. An old
    # request with an explicit Qwen ID but no preset could also have run ChatR.
    legacy = {k: v for k, v in payload.items() if k != 'model'}
    if QWEN in models:
        for tier in tiers:
            yield {**legacy, 'preset': tier}
    if preset is None or (model == CHATR and preset == 'fast'):
        yield {**legacy, 'preset': 'chatr'}
