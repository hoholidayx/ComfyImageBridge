"""Windows H3 Omni conditioning and time estimates for ordinary PNG-guided clips."""
from math import prod, sqrt

from ..video import resources
from ..video.timing import timing_capabilities, valid_calibration_frames
from ..video.graph import floor_grid, measured_size_allowed, parse_resolution, render_grid
from ..video.sizing import size_text
from .compiler import frame_count
from .inputs import max_references


guide_slots = ('first_png', 'last_png')


def conditioning_pixels(sizes, render):
    area = prod(render)
    references = [size for slot, size in sizes.items() if slot.startswith('reference_png_')]
    guides = [size for slot, size in sizes.items() if slot in guide_slots or slot.startswith('keyframe_png_')]
    if not references:
        # The frame-guide workflow separately encodes its first available guide as Picture 1.
        references = guides[:1]
    conditioning = len(guides) * area
    for w, h in references:
        # MiniMaxH3ReferenceToVideo ref_image_size=match keeps small pictures and caps their area to the canvas.
        scale = min(1, sqrt(area / (w * h)))
        conditioning += aligned(w * scale) * aligned(h * scale)
    return conditioning


def orientation(size):
    return (size[0] > size[1]) - (size[0] < size[1])


def aligned(side):
    return max(render_grid, round(side / render_grid) * render_grid)


class ResourceProfile:
    def __init__(self, rows):
        if not isinstance(rows, list) or not rows:
            raise ValueError('omni.image_resource_limits requires at least one measured limit')
        self.limits = []
        for row in rows:
            if not isinstance(row, dict) or row.keys() - {'frames'} != {'resolution', 'prepared_pixels', 'conditioning_pixels', 'seconds'}:
                raise ValueError('Each H3 limit requires resolution, prepared_pixels, conditioning_pixels and seconds')
            size = parse_resolution(row['resolution'])
            count = row.get('frames', frame_count)
            if (not measured_size_allowed(size)
                    or not valid_calibration_frames(count)
                    or type(row['prepared_pixels']) is not int or row['prepared_pixels'] < 1
                    or type(row['conditioning_pixels']) is not int or row['conditioning_pixels'] < 1
                    or type(row['seconds']) is not int or row['seconds'] < 1):
                raise ValueError('Invalid measured H3 resource limit')
            width, height = floor_grid(*size)
            self.limits.append({**row, 'resolution': size_text(size), 'render_pixel_frames': width * height * count})

    def measure(self, sizes, render, work, prepared):
        conditioning = conditioning_pixels(sizes, render)
        direction = orientation(render)
        seconds = min((row['seconds'] for row in self.limits
                       if orientation(parse_resolution(row['resolution'])) == direction
                       and work <= row['render_pixel_frames'] and prepared <= row['prepared_pixels']
                       and conditioning <= row['conditioning_pixels']), default=None)
        return conditioning, seconds

    def prepare(self, intent, images):
        return resources.prepare(intent, images, error_code='invalid_request', measure=self.measure)

    def capabilities(self):
        return {
            **resources.capabilities(), **timing_capabilities(), 'max_reference_images': max_references,
            'max_total_images': max_references + len(guide_slots), 'limits': self.limits,
        }
