"""MiniMax H3 still-image model and the deployed reference-encoding limits."""
import math

MODEL = 'minimax-h3-image'
MAX_REFERENCES = 16
GRID = 32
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
    return max(GRID, round(value / GRID) * GRID)


def canvas(size, references):
    mode = size.get('mode', 'follow_image')
    if mode == 'explicit':
        w, h = size.get('width'), size.get('height')
        if not all(type(v) is int and 64 <= v <= 2048 and v % GRID == 0 for v in (w, h)):
            raise ValueError('H3 Image explicit width and height must be 64..2048, divisible by 32')
        return w, h
    if mode == 'aspect_ratio':
        ratio = size['aspect_ratio']
        if ratio not in ('1:1', '2:3', '3:2', '3:4', '4:3', '9:16', '16:9', '21:9'):
            raise ValueError('Unsupported H3 Image aspect ratio')
        a, b = map(int, ratio.split(':'))
        return aligned(1024 * math.sqrt(a/b)), aligned(1024 * math.sqrt(b/a))
    if mode != 'follow_image':
        raise ValueError('Unsupported H3 Image output size')
    if not references:
        return 1024, 1024
    w, h = references[0]
    scale = min(1, 2048 / max(w, h))
    return max(64, aligned(w * scale)), max(64, aligned(h * scale))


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
        if not (0 < w <= 8192 and 0 < h <= 8192 and w * h <= 32_000_000):
            raise ValueError(f'H3 Image reference {index} exceeds the input dimensions limit')
        vision = encoded_area(w, h, 1024)
        vae = encoded_area(w, h, 2048)
        if max(vision, vae) > config['max_reference_pixels']:
            raise ValueError(f"H3 Image reference {index} encodes to {max(vision, vae)} pixels, limit {config['max_reference_pixels']}")
        reference_pixels += vision + vae
    width, height = canvas(size, references)
    total = width * height + reference_pixels
    if total > config['max_total_pixels']:
        raise ValueError(f"H3 Image canvas and encoded references total {total} pixels, limit {config['max_total_pixels']}")
    return {'mode': 'explicit', 'width': width, 'height': height}
