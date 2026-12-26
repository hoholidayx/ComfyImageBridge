"""Independent Windows admission profiles for DWD frame guides."""
from math import prod

from ...backend import WorkflowRejected
from ...client import png_size
from ..video import maximum_seconds, slow_seconds
from ..video.timing import timing_receipt
from ..video.graph import max_output_side, measured_size_allowed, parse_resolution, render_grid, render_size
from ..video.images import prepare_video_pngs
from ..video.sizing import dimensions, even_size, output_limits, presets, sample_sizes, size_text, suggest_resolution
from .compiler import frames


class ResourceProfile:
    def __init__(self, limits):
        self.limits = {item['resolution']: item['seconds'] for item in limits}
        self.seconds_by_area = {}
        for resolution, seconds in self.limits.items():
            area = prod(render_size(*parse_resolution(resolution)))
            self.seconds_by_area[area] = max(self.seconds_by_area.get(area, 0), seconds)

    def estimate(self, size, count=frames):
        if measured_size_allowed(size):
            area = prod(render_size(*size))
            return min((seconds for measured, seconds in self.seconds_by_area.items()
                        if area * count <= measured * frames), default=None)
        return None

    def reject(self, size, count=frames):
        exceeded = output_limits(size) or {'render_pixel_frames': {
            'actual': self.pixel_budget(size, 1) * count,
            'limit': max(self.seconds_by_area) * frames,
        }}
        key, value = next(iter(exceeded.items()))
        label = {'output_long_edge': '成片长边', 'output_short_edge': '成片短边',
                 'render_pixel_frames': '渲染像素 × 帧数'}[key]
        bound = value.get('limit', value.get('minimum'))
        message = f"H3 DWD 超出实测范围（{label} {value['actual']:,} / {bound:,}）。"
        alternative = suggest_resolution(size, lambda candidate: self.estimate(candidate, count) is not None)
        if alternative:
            message += f'保留画幅和全部素材可试 {alternative}。'
        raise WorkflowRejected('resolution_unavailable', message,
                               details={'limits': exceeded, 'suggested_resolution': alternative})

    def prepare(self, payload, inputs):
        requested = dimensions(payload, inputs)
        actual = even_size(requested)
        timing = timing_receipt(payload)
        seconds = self.estimate(actual, timing['frames'])
        if seconds is None:
            self.reject(actual, timing['frames'])
        render = render_size(*actual)
        guide_count = len(inputs)
        budget = prod(render) * guide_count
        prepared, warnings = prepare_video_pngs(inputs, budget, explain=True)
        if requested != actual:
            warnings.insert(0, {'code': 'resolution_adjusted', 'from': size_text(requested), 'to': size_text(actual),
                                'reasons': ['mp4_even_dimensions']})
        image_sizes = {slot: png_size(data) for slot, data in prepared.items()}
        receipt = {
            'requested_resolution': size_text(requested), 'actual_resolution': size_text(actual), 'warnings': warnings,
            'resource_policy': True, 'image_count': guide_count, 'render_resolution': size_text(render),
            'prepared_pixels': sum(map(prod, image_sizes.values())), 'conditioning_pixels': budget,
            **timing, 'render_pixel_frames': prod(render) * timing['frames'], 'generate_audio': payload['generate_audio'],
            'image_sizes': {slot: size_text(size) for slot, size in image_sizes.items()},
            'estimated_seconds': seconds, 'slow': seconds > slow_seconds,
        }
        if render != actual:
            receipt['render_adjustment'] = 'h3_render_grid'
        return {**payload, 'resolution': size_text(actual), 'preparation': receipt}, prepared

    def capabilities(self):
        available = dict.fromkeys(size_text(size) for size in presets if self.estimate(size) is not None)
        available.update(dict.fromkeys(self.limits))
        profiles = []
        for resolution, seconds in self.limits.items():
            area = self.pixel_budget(parse_resolution(resolution), 1)
            profiles.append({'resolution': resolution, 'estimated_seconds': seconds,
                             'first_frame_pixel_budget': area, 'dual_frame_pixel_budget': area * 2,
                             'render_pixel_frames': area * frames})
        return {
            'presets': list(available), 'profiles': profiles,
            'default_resolutions': {ratio: size_text(size) for ratio, size in sample_sizes.items()
                                    if size_text(size) in available},
            'max_output_side': max_output_side, 'min_output_side': render_grid,
            'slow_seconds': slow_seconds, 'max_estimated_seconds': maximum_seconds,
        }

    @staticmethod
    def pixel_budget(size, guide_count):
        return prod(render_size(*size)) * guide_count
