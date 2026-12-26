"""Windows image-guided video. Calibration affects feedback only, never input bytes or output size."""
from math import prod

from ...client import png_size
from . import advisory_seconds, slow_seconds
from .graph import hd_short_edge, max_output_pixels, render_grid, render_size
from .sizing import output_size, presets, sample_short_edge, sample_sizes, size_text
from .timing import timing_receipt


def capabilities():
    return {
        'default_short_edge': sample_short_edge,
        'default_resolutions': {ratio: size_text(size) for ratio, size in sample_sizes.items()},
        'presets': [size_text(size) for size in presets],
        'max_output_pixels': max_output_pixels, 'min_output_side': render_grid,
        'recommended_image_pixels': max_output_pixels, 'slow_seconds': slow_seconds,
        'advisory_seconds': advisory_seconds,
    }


def prepare(intent, images, *, error_code, measure):
    requested, actual = output_size(intent, images, error_code)
    render = render_size(*actual)
    timing = timing_receipt(intent)
    sizes = {slot: png_size(data) for slot, data in images.items()}
    work = prod(render) * timing['frames']
    prepared = sum(map(prod, sizes.values()))
    conditioning, seconds = measure(sizes, render, work, prepared)
    warnings = []
    if requested != actual:
        warnings.append({'code': 'resolution_adjusted', 'from': size_text(requested), 'to': size_text(actual),
                         'reasons': ['mp4_even_dimensions']})
    for slot, size in sizes.items():
        if prod(size) > max_output_pixels:
            warning = {'code': 'source_over_pixels', 'pixels': prod(size), 'limit': max_output_pixels}
        elif min(actual) >= hd_short_edge and min(size) < hd_short_edge:
            warning = {'code': 'source_below_hd'}
        else:
            continue
        warnings.append({**warning, 'slot': slot, 'from': size_text(size), 'to': size_text(size)})
    if seconds is None:
        warnings.append({'code': 'timing_unverified', 'advisory_seconds': advisory_seconds})
    elif seconds > advisory_seconds:
        warnings.append({'code': 'estimated_over_budget', 'advisory_seconds': advisory_seconds})
    receipt = {
        'resource_policy': 1, 'requested_resolution': size_text(requested), 'actual_resolution': size_text(actual),
        'render_resolution': size_text(render), 'warnings': warnings, 'estimated_seconds': seconds,
        'slow': seconds is not None and seconds > slow_seconds, **timing,
        'image_count': len(images), 'image_sizes': {slot: size_text(size) for slot, size in sizes.items()},
        'prepared_pixels': prepared, 'conditioning_pixels': conditioning,
        'render_pixel_frames': work,
    }
    if 'generate_audio' in intent:
        receipt['generate_audio'] = intent['generate_audio']
    if render != actual:
        receipt['render_adjustment'] = 'h3_render_grid'
    return {**intent, 'resolution': size_text(actual), 'preparation': receipt}, images
