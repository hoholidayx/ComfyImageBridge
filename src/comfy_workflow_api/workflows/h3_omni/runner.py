"""H3 Omni workflow adapter and its image/reference admission policy."""
from hashlib import sha256
import json
from math import log
import os

from ...backend import WorkflowRejected
from ..video.timing import delivery_frames, fps
from ..video.graph import max_output_side
from ..video.runner import VideoRunner, main as run_worker
from . import max_av_image_pixels, max_total_image_pixels
from .compiler import (
    check_live, compile_graph, default_dimensions, default_resolution, dimensions_allowed,
    output_namespace, parse_resolution, snapshot, workflow_id,
)
from .inputs import normalize_guides, prepare_omni_pngs, validate_omni_pngs
from .resources import ResourceProfile
from ..video.sizing import validate_output

reference_extensions = {'reference_mp4': '.mp4', 'reference_wav': '.wav'}


class OmniRunner(VideoRunner):
    workflow = workflow_id
    input_namespace = 'comfy-bridge-omni'
    output_namespace = output_namespace
    input_extensions = reference_extensions
    compiler_revision = 2

    def __init__(self, api):
        config = api.settings['omni']
        super().__init__(api, config)
        snapshot_hash = snapshot()[0]['snapshot_sha256']
        self.version = sha256(f'{self.workflow}:{self.compiler_revision}:{snapshot_hash}'.encode('ascii')).hexdigest()
        self.resource_profile = ResourceProfile(config['image_resource_limits']) if 'image_resource_limits' in config else None
        if self.resource_profile is not None:
            limits = json.dumps(self.resource_profile.limits, sort_keys=True, separators=(',', ':'))
            self.version = sha256(f'{self.version}:windows-image-v2:{limits}'.encode()).hexdigest()
        self.output_dimensions = config.get('output_dimensions')
        self.image_profiles = {parse_resolution(item['resolution']): item['max_images']
                               for item in config.get('image_profiles', [])}
        self.image_capacities = {default_dimensions: 11}
        if self.output_dimensions:
            limits = self.output_dimensions
            widths = range(limits['min_width'], min(limits['max_width'], max_output_side) + 1, limits['width_step'])
            heights = range(limits['min_height'], min(limits['max_height'], max_output_side) + 1, limits['height_step'])
            self.image_capacities.update(((w, h), 11) for w in widths if w >= 32 and w % 16 == 0
                                         for h in heights if h >= 32 and h % 16 == 0)
        self.image_capacities.update(self.image_profiles)
        self.image_pixel_budget = config.get('max_total_image_pixels', max_total_image_pixels)

    @staticmethod
    def status_context(payload):
        width, height = parse_resolution(payload.get('resolution', default_resolution))
        return {'width': width, 'height': height, 'fps': fps,
                'frames': payload.get('target_frames', delivery_frames(payload))}

    def requires_audio(self, inputs):
        return self.resource_profile is not None or os.name == 'nt' or bool(reference_extensions.keys() & inputs.keys())

    def check_graph(self, graph):
        check_live(self.client, graph)

    def legacy_payload(self, normalized, stored):
        if (self.resource_profile is not None and normalized.get('resolution') == default_resolution
                and not stored.get('preparation', {}).get('resource_policy')):
            return {key: value for key, value in normalized.items() if key != 'resolution'}
        return None

    normalize_input = staticmethod(normalize_guides)

    def normalize(self, payload):
        return self.normalize_input(payload, measured=self.resource_profile is not None)

    def prepare_submission(self, payload, inputs):
        # Native AV and retake keep their own admission contracts and image budgets.
        if reference_extensions.keys() & inputs.keys():
            return payload, inputs
        if self.resource_profile is not None:
            return self.resource_profile.prepare(payload, inputs)
        requested = payload.get('resolution', default_resolution)
        actual = self.image_resolution(requested, len(inputs))
        prepared, warnings = prepare_omni_pngs(inputs, self.image_pixel_budget)
        if actual != requested:
            warnings.insert(0, {'code': 'resolution_adjusted', 'from': requested, 'to': actual})
        receipt = {'requested_resolution': requested, 'actual_resolution': actual, 'warnings': warnings,
                   'image_count': len(inputs)}
        payload = {**payload, 'preparation': receipt}
        if actual == default_resolution:
            payload.pop('resolution', None)
        else:
            payload['resolution'] = actual
        return payload, prepared

    def image_bounds(self, width, height, image_count):
        orientation = (width > height) - (width < height)
        return [(w, h) for (w, h), capacity in self.image_capacities.items()
                if image_count <= capacity and (w > h) - (w < h) == orientation]

    def image_resolution(self, requested, image_count):
        width, height = parse_resolution(requested)
        matching = self.image_bounds(width, height, image_count)
        if not matching:
            raise WorkflowRejected('invalid_request', f'No verified H3 Omni resolution for {requested} with {image_count} images')
        if self.image_profiles:
            sizes = []
            for max_width, max_height in matching:
                fitted_width = min(width, max_width, width * max_height // height)
                fitted_height = min(height, max_height, height * max_width // width)
                sizes.append((max(32, fitted_width // 2 * 2), max(32, fitted_height // 2 * 2)))
            return '{}x{}'.format(*max(sizes, key=lambda size: size[0] * size[1]))
        long_side = max(width, height)
        capped_side = min(long_side, max_output_side)
        narrower = [(w, h) for w, h in matching
                    if w * long_side <= width * capped_side and h * long_side <= height * capped_side]
        aspect = log(width / height)
        pixels = width * height * (capped_side / long_side)**2
        best = min(narrower or matching,
                   key=lambda size: (abs(log(size[0] / size[1]) - aspect),
                                     abs(size[0] * size[1] - pixels), size[0] * size[1], size))
        return '{}x{}'.format(*best)

    def validate_submission(self, payload, inputs):
        budget = self.image_pixel_budget
        if reference_extensions.keys() & inputs.keys():
            budget = min(budget, max_av_image_pixels)
        elif self.resource_profile is not None:
            budget = None
        validate_omni_pngs(inputs, budget)

    def check_admission(self, payload):
        resolution = payload.get('resolution', default_resolution)
        width, height = parse_resolution(resolution)
        preparation = payload.get('preparation', {})
        if self.resource_profile is not None and not payload.get('has_video_reference') and not payload.get('has_audio_reference'):
            validate_output((width, height), 'invalid_request')
            return
        if self.image_profiles and 'image_count' in preparation:
            requested = parse_resolution(preparation['requested_resolution'])
            bounds = self.image_bounds(*requested, preparation['image_count'])
            allowed = min(width, height) >= 32 and width % 2 == height % 2 == 0 and any(
                width <= max_width and height <= max_height for max_width, max_height in bounds
            )
        else:
            size = (width, height)
            allowed = size in self.image_profiles or dimensions_allowed(size, self.output_dimensions)
        if not allowed:
            raise WorkflowRejected('invalid_request', f'H3 Omni resolution {resolution} is not enabled on this Bridge')

    def compile_task(self, job, payload, paths):
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths.get('first_png'), paths.get('last_png'),
                             resolution=payload.get('resolution', default_resolution), length=delivery_frames(payload),
                             render_resolution=payload.get('preparation', {}).get('render_resolution'))

def main(runner_type=OmniRunner):
    run_worker(runner_type)


if __name__ == '__main__':
    main()
