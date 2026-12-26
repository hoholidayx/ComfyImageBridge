"""Shared output sizing for the measured H3 workflows."""
from math import prod, sqrt

from ...backend import WorkflowRejected
from ...media_input import oriented_png_size
from .graph import max_output_side, max_output_pixels, output_size_allowed, parse_resolution, render_grid


sample_short_edge = 480
sample_sizes = {'16:9': (864, 486), '9:16': (486, 864), '1:1': (480, 480)}
presets = (*sample_sizes.values(), (1024, 576), (576, 1024), (700, 700), (720, 720), (960, 960), (1280, 720), (720, 1280))


def size_text(size):
    return '{}x{}'.format(*size)


def even_neighbors(value):
    return range(value // 2 * 2, ((value + 1) // 2) * 2 + 1, 2)


def even_size(size):
    width, height = size
    candidates = [(w, h) for w in even_neighbors(width) for h in even_neighbors(height) if w and h]
    bounded = [candidate for candidate in candidates if output_size_allowed(candidate)]
    return min(bounded or candidates,
               key=lambda candidate: (abs(candidate[0] / candidate[1] - width / height), candidate[0] * candidate[1]))


def dimensions(intent, images):
    if 'resolution' in intent:
        return parse_resolution(intent['resolution'])
    ratio = intent.get('aspect_ratio')
    if ratio in sample_sizes:
        return sample_sizes[ratio]
    if ratio:
        width, height = map(int, ratio.split(':'))
    else:
        width, height = oriented_png_size(next(iter(images.values())))
    for standard, size in sample_sizes.items():
        w, h = map(int, standard.split(':'))
        if width * h == height * w:
            return size
    scale = min(sample_short_edge / min(width, height), max_output_side / max(width, height))
    return tuple(max(render_grid, round(side * scale / 2) * 2) for side in (width, height))


def validate_output(size, error_code):
    if output_size_allowed(size):
        return
    if min(size) < render_grid:
        limits = {'output_short_edge': {'actual': min(size), 'minimum': render_grid}}
        message = f'成片短边至少 {render_grid} 像素。'
    elif prod(size) > max_output_pixels:
        limits = {'output_pixels': {'actual': prod(size), 'limit': max_output_pixels}}
        message = f'成片每帧 {prod(size):,} 像素，超过上限 {max_output_pixels:,}。'
    else:
        raise WorkflowRejected(error_code, 'MP4 成片宽高须为偶数。')
    scale = sqrt(max_output_pixels / prod(size))
    target = tuple(max(render_grid, int(side * scale / 2) * 2) for side in size)
    suggestion = size_text(target) if output_size_allowed(target) else None
    if suggestion:
        message += f'可选 {suggestion}，或自定义上限内的尺寸。'
    raise WorkflowRejected(error_code, message, details={'limits': limits, 'suggested_resolution': suggestion})


def output_size(intent, images, error_code):
    requested = dimensions(intent, images)
    actual = even_size(requested)
    if prod(requested) > max_output_pixels:
        validate_output(requested, error_code)
    validate_output(actual, error_code)
    return requested, actual
