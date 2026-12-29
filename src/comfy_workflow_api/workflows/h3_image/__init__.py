"""MiniMax H3 still-image model and the deployed reference-encoding limits."""
import math

from ..image_contract import (
    ASPECT_RATIOS, DEFAULT_OUTPUT_SIDE, DIMENSION_MULTIPLE, MAX_IMAGE_PIXELS,
    MAX_IMAGE_SIDE, MAX_OUTPUT_SIDE, MIN_OUTPUT_SIDE, QUALITY, valid_output_side,
)

MODEL = 'minimax-h3-image'
MAX_REFERENCES = 16
DEFAULT_PRESET = QUALITY
DEFAULT_LIMITS = {'max_images': 2, 'max_reference_pixels': 4_194_304, 'max_total_pixels': 12_582_912}


def configure(settings):
    config = settings.setdefault('h3_image', {})
    if not isinstance(config, dict) or type(config.setdefault('enabled', False)) is not bool:
        raise ValueError('h3_image.enabled must be a boolean')
    for key, default in DEFAULT_LIMITS.items():
        limit = config.setdefault(key, default)
        if type(limit) is not int or limit <= 0:
            raise ValueError(f'h3_image.{key} must be a positive integer')
    if config['max_images'] > MAX_REFERENCES:
        raise ValueError(f'h3_image.max_images must be at most {MAX_REFERENCES}')


def aligned(value):
    return max(DIMENSION_MULTIPLE, round(value / DIMENSION_MULTIPLE) * DIMENSION_MULTIPLE)


def canvas(size, references):
    mode = size.get('mode', 'follow_image')
    if mode == 'explicit':
        w, h = size.get('width'), size.get('height')
        if not all(valid_output_side(v) for v in (w, h)):
            raise ValueError(f'H3 Image explicit width and height must be {MIN_OUTPUT_SIDE}..{MAX_OUTPUT_SIDE}, '
                             f'divisible by {DIMENSION_MULTIPLE}')
        return w, h
    if mode == 'aspect_ratio':
        ratio = size['aspect_ratio']
        if ratio not in ASPECT_RATIOS:
            raise ValueError('Unsupported H3 Image aspect ratio')
        a, b = map(int, ratio.split(':'))
        return aligned(DEFAULT_OUTPUT_SIDE * math.sqrt(a/b)), aligned(DEFAULT_OUTPUT_SIDE * math.sqrt(b/a))
    if mode != 'follow_image':
        raise ValueError('Unsupported H3 Image output size')
    if not references:
        return DEFAULT_OUTPUT_SIDE, DEFAULT_OUTPUT_SIDE
    w, h = references[0]
    scale = min(1, MAX_OUTPUT_SIDE / max(w, h))
    return max(MIN_OUTPUT_SIDE, aligned(w * scale)), max(MIN_OUTPUT_SIDE, aligned(h * scale))


def encoded_area(w, h, max_short):
    # MiniMaxH3ImageConditioning scales the short edge independently for vision and VAE.
    short = min(w, h)
    scale = min(max(short, 1024), max_short) / short
    return aligned(w * scale) * aligned(h * scale)


def check_budget(config, size, references):
    count = len(references)
    if count > config['max_images']:
        raise ValueError(f"H3 Image received {count} references, limit {config['max_images']}")
    reference_pixels = 0
    for index, (w, h) in enumerate(references, 1):
        if not (0 < w <= MAX_IMAGE_SIDE and 0 < h <= MAX_IMAGE_SIDE and w * h <= MAX_IMAGE_PIXELS):
            raise ValueError(f'H3 Image reference {index} exceeds the input dimensions limit: {w}x{h}, '
                             f'maximum side {MAX_IMAGE_SIDE}, maximum pixels {MAX_IMAGE_PIXELS}')
        vision = encoded_area(w, h, 1024)
        vae = encoded_area(w, h, 2048)
        if max(vision, vae) > config['max_reference_pixels']:
            raise ValueError(f"H3 Image reference {index} encodes to {max(vision, vae)} pixels, limit {config['max_reference_pixels']}")
        reference_pixels += vision + vae
    width, height = canvas(size, references)
    total = width * height + reference_pixels
    if total > config['max_total_pixels']:
        raise ValueError(f"H3 Image canvas {width}x{height} and encoded references total {total} pixels, "
                         f"limit {config['max_total_pixels']}")
    return {'mode': 'explicit', 'width': width, 'height': height}
