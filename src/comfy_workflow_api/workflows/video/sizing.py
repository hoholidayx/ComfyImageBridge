"""Shared output sizing for the measured H3 workflows."""
from ...media_input import oriented_png_size
from .graph import max_output_side, measured_size_allowed, parse_resolution, render_grid


sample_short_edge = 480
sample_sizes = {'16:9': (864, 486), '9:16': (486, 864), '1:1': (480, 480)}
presets = (*sample_sizes.values(), (1024, 576), (576, 1024), (700, 700), (1280, 720), (720, 1280))


def size_text(size):
    return '{}x{}'.format(*size)


def orientation(size):
    return (size[0] > size[1]) - (size[0] < size[1])


def even_neighbors(value):
    return range(value // 2 * 2, ((value + 1) // 2) * 2 + 1, 2)


def even_size(size):
    width, height = size
    candidates = [(w, h) for w in even_neighbors(width) for h in even_neighbors(height) if w and h]
    bounded = [candidate for candidate in candidates if measured_size_allowed(candidate)]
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


def output_limits(size):
    if max(size) > max_output_side:
        return {'output_long_edge': {'actual': max(size), 'limit': max_output_side}}
    if min(size) < render_grid:
        return {'output_short_edge': {'actual': min(size), 'minimum': render_grid}}
    return {}


def suggest_resolution(target, available):
    long_side = max(target)
    closest = None
    for candidate_side in range(min(max_output_side, long_side - 2), render_grid - 1, -2):
        size = tuple(2 * round(side * candidate_side / (2 * long_side)) for side in target)
        if orientation(size) == orientation(target) and available(size):
            if size[0] * target[1] == size[1] * target[0]:
                return size_text(size)
            if closest is None:
                closest = size_text(size)
    return closest
