"""DWD time estimates from measured render workloads."""
from math import prod

from ..video import resources
from ..video.graph import floor_grid, parse_resolution
from .compiler import frames


class ResourceProfile:
    def __init__(self, limits):
        self.profiles = []
        self.seconds_by_work = {}
        for item in limits:
            resolution = item['resolution']
            count = item.get('frames', frames)
            work = prod(floor_grid(*parse_resolution(resolution))) * count
            self.seconds_by_work[work] = max(self.seconds_by_work.get(work, 0), item['seconds'])
            self.profiles.append({'resolution': resolution, 'frames': count, 'estimated_seconds': item['seconds'],
                                  'render_pixel_frames': work})

    def measure(self, sizes, render, work, _prepared):
        seconds = min((seconds for limit, seconds in self.seconds_by_work.items() if work <= limit), default=None)
        return prod(render) * len(sizes), seconds

    def prepare(self, payload, inputs):
        return resources.prepare(payload, inputs, error_code='resolution_unavailable', measure=self.measure)

    def capabilities(self):
        return {**resources.capabilities(), 'profiles': self.profiles}
