"""Independent Windows admission profiles for DWD frame guides."""
from io import BytesIO

from PIL import Image

from ...client import png_size
from ..video import maximum_seconds, slow_seconds
from ..video.graph import parse_resolution, render_size
from ..video.images import prepare_video_pngs
from .inputs import unsupported_resolution


sample_sizes = {'9:16': '486x864', '16:9': '864x486', '1:1': '480x480'}


def orientation(width, height):
    return '16:9' if width > height else '9:16' if height > width else '1:1'


class ResourceProfile:
    def __init__(self, limits):
        self.limits = {item['resolution']: item['seconds'] for item in limits}

    def dimensions(self, payload, image):
        if 'resolution' in payload:
            requested = payload['resolution']
            if requested in self.limits:
                return requested, requested
            width, height = parse_resolution(requested)
            candidates = [(parse_resolution(size), size) for size in self.limits]
            compatible = [(abs(w / h - width / height), w * h, size) for (w, h), size in candidates
                          if abs(w - width) <= width % 2 and abs(h - height) <= height % 2]
            if compatible:
                return requested, min(compatible)[2]
            raise unsupported_resolution(requested, self.limits)
        ratio = payload.get('aspect_ratio')
        if ratio is None:
            with Image.open(BytesIO(image), formats=['PNG']) as source:
                width, height = source.size
                if source.getexif().get(274) in (5, 6, 7, 8):
                    width, height = height, width
            ratio = orientation(width, height)
        size = sample_sizes.get(ratio)
        if size not in self.limits:
            raise unsupported_resolution(ratio, self.limits)
        return size, size

    def prepare(self, payload, inputs):
        requested, actual = self.dimensions(payload, next(iter(inputs.values())))
        width, height = render_size(*parse_resolution(actual))
        guide_count = len(inputs)
        budget = self.pixel_budget(actual, guide_count)
        prepared, warnings = prepare_video_pngs(inputs, budget, explain=True)
        if requested != actual:
            warnings.insert(0, {'code': 'resolution_adjusted', 'from': requested, 'to': actual,
                                'reasons': ['mp4_even_dimensions']})
        seconds = self.limits[actual]
        prepared_pixels = sum(w * h for w, h in map(png_size, prepared.values()))
        return {**payload, 'resolution': actual, 'preparation': {
            'requested_resolution': requested, 'actual_resolution': actual, 'warnings': warnings,
            'resource_policy': True, 'image_count': guide_count, 'render_resolution': f'{width}x{height}',
            'prepared_pixels': prepared_pixels, 'conditioning_pixels': budget,
            'generate_audio': payload['generate_audio'],
            'estimated_seconds': seconds, 'slow': seconds > slow_seconds,
        }}, prepared

    def capabilities(self):
        return {'presets': list(self.limits), 'default_resolutions': {
                    ratio: size for ratio, size in sample_sizes.items() if size in self.limits},
                'profiles': [{'resolution': size, 'estimated_seconds': seconds,
                              'first_frame_pixel_budget': self.pixel_budget(size, 1),
                              'dual_frame_pixel_budget': self.pixel_budget(size, 2)}
                             for size, seconds in self.limits.items()],
                'slow_seconds': slow_seconds, 'max_estimated_seconds': maximum_seconds}

    @staticmethod
    def pixel_budget(resolution, guide_count):
        width, height = render_size(*parse_resolution(resolution))
        return width * height * guide_count
