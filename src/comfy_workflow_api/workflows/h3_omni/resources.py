"""Measured Windows capacity for ordinary PNG-guided H3 clips."""
from math import sqrt

from ...backend import WorkflowRejected
from ...client import png_size
from . import max_total_image_pixels
from ..video import maximum_seconds, slow_seconds
from ..video.timing import max_frames, render_frames, timing_capabilities, timing_receipt
from ..video.graph import max_output_side, measured_size_allowed, parse_resolution, render_grid, render_size
from ..video.sizing import dimensions, even_size, orientation, output_limits, presets, sample_sizes, size_text, suggest_resolution
from .compiler import frame_count
from .inputs import max_references, prepare_omni_pngs


guide_slots = ('first_png', 'last_png')
metrics = ('render_pixel_frames', 'prepared_pixels', 'conditioning_pixels')


def footprints(sizes, output, frames=frame_count):
    width, height = render_size(*output)
    area = width * height
    references = [size for slot, size in sizes.items() if slot.startswith('reference_png_')]
    guides = [sizes[slot] for slot in guide_slots if slot in sizes]
    if not references:
        # The frame-guide workflow separately encodes its first available guide as Picture 1.
        references = guides[:1]
    conditioning = len(guides) * area
    for w, h in references:
        # MiniMaxH3ReferenceToVideo ref_image_size=match keeps small pictures and caps their area to the canvas.
        scale = min(1, sqrt(area / (w * h)))
        conditioning += aligned(w * scale) * aligned(h * scale)
    return dict(zip(metrics, (area * frames, sum(w * h for w, h in sizes.values()), conditioning), strict=True))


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
                    or type(count) is not int or not 5 <= count <= render_frames(max_frames) or render_frames(count) != count
                    or type(row['prepared_pixels']) is not int or not 1 <= row['prepared_pixels'] <= max_total_image_pixels
                    or type(row['conditioning_pixels']) is not int or row['conditioning_pixels'] < 1
                    or type(row['seconds']) is not int or not 1 <= row['seconds'] <= maximum_seconds):
                raise ValueError('Invalid measured H3 resource limit')
            width, height = render_size(*size)
            self.limits.append({**row, 'resolution': size_text(size), 'render_pixel_frames': width * height * count})
        self.prepared_pixels = max(row['prepared_pixels'] for row in self.limits)

    def matching(self, size):
        return [limit for limit in self.limits if orientation(parse_resolution(limit['resolution'])) == orientation(size)]

    def estimate(self, size, used):
        if measured_size_allowed(size):
            return min((row['seconds'] for row in self.matching(size)
                        if all(used[metric] <= row[metric] for metric in metrics)), default=None)
        return None

    def prepare(self, intent, images, pixel_budget):
        try:
            requested = dimensions(intent, images)
            actual = even_size(requested)
            w, h = render_size(*actual)
            timing = timing_receipt(intent)
            count = timing['frames']
            budgets = {min(pixel_budget, limit['prepared_pixels']) for limit in self.matching(actual)
                       if w * h * count <= limit['render_pixel_frames']}
            if not budgets:
                budgets.add(min(pixel_budget, self.prepared_pixels))
            for budget in sorted(budgets, reverse=True):
                copies, warnings = prepare_omni_pngs(images, budget, explain=True)
                sizes = {slot: png_size(data) for slot, data in copies.items()}
                used = footprints(sizes, actual, count)
                seconds = self.estimate(actual, used)
                if seconds is not None:
                    break
            else:
                self.reject(actual, sizes, used, count)
        except OSError as exc:
            raise ValueError('Expected valid PNG frame guides and references') from exc
        if actual != requested:
            warnings.insert(0, {'code': 'resolution_adjusted', 'from': size_text(requested), 'to': size_text(actual),
                                'reasons': ['mp4_even_dimensions']})
        render = render_size(*actual)
        receipt = {
            'resource_policy': 1, 'requested_resolution': size_text(requested), 'actual_resolution': size_text(actual),
            'render_resolution': size_text(render), 'warnings': warnings, 'estimated_seconds': seconds,
            'slow': seconds > slow_seconds, **used, **timing,
            'image_sizes': {slot: size_text(size) for slot, size in sizes.items()},
        }
        if render != actual:
            receipt['render_adjustment'] = 'h3_render_grid'
        return {**intent, 'resolution': size_text(actual), 'preparation': receipt}, copies

    def reject(self, size, images, used, count):
        limits = self.matching(size)
        exceeded = output_limits(size)
        if not exceeded:
            if limits:
                # Report the nearest jointly measured combination rather than combining unrelated maxima.
                nearest = min(limits, key=lambda row: max(used[metric] / row[metric] for metric in metrics))
                exceeded = {metric: {'actual': used[metric], 'limit': nearest[metric]}
                            for metric in metrics if used[metric] > nearest[metric]}
            else:
                exceeded = {'orientation': {'actual': ('square', 'landscape', 'portrait')[orientation(size)]}}
        alternative = suggest_resolution(size, lambda candidate: self.estimate(candidate, footprints(images, candidate, count)) is not None)
        details = {'limits': exceeded, 'suggested_resolution': alternative}
        labels = {
            'output_long_edge': '成片长边', 'output_short_edge': '成片短边', 'orientation': '成片画幅',
            'render_pixel_frames': '渲染像素 × 帧数', 'prepared_pixels': '处理后素材总像素',
            'conditioning_pixels': '模型编码像素',
        }
        causes = '、'.join(f"{labels[key]} {value['actual']:,} / {value.get('limit', value.get('minimum')):,}"
                          if 'limit' in value or 'minimum' in value else labels[key] for key, value in exceeded.items())
        message = f'H3 Omni 超出实测范围（{causes}）。'
        message += ('保留画幅和全部素材可试 ' + alternative + '。' if alternative
                    else '当前素材组合没有已验证的更小尺寸。')
        raise WorkflowRejected('invalid_request', message, details=details)

    def capabilities(self):
        available = {size for size in presets
                     if self.estimate(size, footprints({'reference_png_0': (1, 1)}, size)) is not None}
        return {
            'default_resolutions': {ratio: size_text(size) for ratio, size in sample_sizes.items() if size in available},
            'presets': [size_text(size) for size in presets if size in available],
            'max_output_side': max_output_side, 'min_output_side': render_grid, **timing_capabilities(),
            'max_reference_images': max_references, 'max_total_images': max_references + len(guide_slots), 'slow_seconds': slow_seconds,
            'maximum_seconds': maximum_seconds, 'limits': self.limits,
        }
