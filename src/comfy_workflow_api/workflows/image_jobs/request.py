"""Validate image jobs and expose the reference media limits to protocol adapters."""
import hashlib
import re
import uuid

from ...client import png_size
from .. import h3_image
from ..image_contract import (
    ASPECT_RATIOS, DEFAULT_OUTPUT_SIDE, DIMENSION_MULTIPLE, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE,
    MAX_OUTPUT_SIDE, MAX_PROMPT_LENGTH, MIN_OUTPUT_SIDE, PRESET_NAMES, SEED_LIMIT, valid_output_side,
)
from ..qwen_uni.contract import (
    CHATR, DEFAULT_MODEL, EDIT_WORKFLOW, MAX_REFERENCES, QWEN, TEXT_WORKFLOW, default_preset,
)


MAX_IMAGE_BYTES = 20 * 1024**2
MAX_IMAGE_TOTAL_BYTES = 32 * 1024**2
SIZE_HINT = (f'Use auto, a ratio ({", ".join(ASPECT_RATIOS)}), or WxH such as 768x1024. '
             f'Each side must be {MIN_OUTPUT_SIDE}–{MAX_OUTPUT_SIDE} and divisible by {DIMENSION_MULTIPLE}.')


class ImageJobError(RuntimeError):
    """A stable service error whose text is safe to return to the caller."""

    def __init__(self, code, message, *, field=None):
        super().__init__(message)
        self.code = code
        self.field = field


def canonical_task_id(value):
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise ImageJobError('invalid_request', 'Use a canonical UUID for the request or task ID')


def _output_size(size, edit):
    if size == 'auto':
        return ({'mode': 'follow_image'} if edit else
                {'mode': 'explicit', 'width': DEFAULT_OUTPUT_SIDE, 'height': DEFAULT_OUTPUT_SIDE})
    if isinstance(size, str):
        if size in ASPECT_RATIOS:
            return {'mode': 'aspect_ratio', 'aspect_ratio': size}
        match = re.fullmatch(r'([0-9]{2,4})x([0-9]{2,4})', size)
        if match:
            width, height = map(int, match.groups())
            if all(valid_output_side(axis) for axis in (width, height)):
                return {'mode': 'explicit', 'width': width, 'height': height}
    raise ImageJobError('invalid_request', 'Invalid size. ' + SIZE_HINT, field='size')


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


def normalize_request(prompt, preset, size, seed, images, model=DEFAULT_MODEL, *, settings=None):
    if model in (CHATR, QWEN):
        workflow = EDIT_WORKFLOW if images else TEXT_WORKFLOW
    elif model == h3_image.MODEL:
        workflow = model
    else:
        raise ImageJobError('model_not_found', 'Choose a model from the image tool model enum.', field='model')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_LENGTH:
        raise ImageJobError('invalid_request', f'Prompt must contain 1–{MAX_PROMPT_LENGTH} characters', field='prompt')
    if preset is None:
        preset = h3_image.DEFAULT_PRESET if model == h3_image.MODEL else default_preset(model, settings)
    if not isinstance(preset, str) or preset not in PRESET_NAMES:
        raise ImageJobError('invalid_request', 'Preset must be one of ' + ', '.join(PRESET_NAMES))
    if seed is not None and (not isinstance(seed, str) or not re.fullmatch(r'[0-9]{1,20}', seed)
                             or int(seed) >= SEED_LIMIT):
        raise ImageJobError('invalid_request', 'Use a uint64 decimal string for seed, e.g. "42".', field='seed')
    maximum = h3_image.MAX_REFERENCES if model == h3_image.MODEL else MAX_REFERENCES
    return {'workflow': workflow, 'model': model, 'prompt': prompt, 'preset': preset,
            'output_size': _output_size(size, bool(images)),
            'seed': str(int(seed)) if seed is not None else None, 'image_hashes': _image_hashes(images, maximum)}
