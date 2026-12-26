"""H3 DWD adapter for the native video queue."""
from hashlib import sha256
import json

from ...backend import WorkflowRejected
from ...media_input import validate_png
from ..video import DWD_MODEL
from ..video.timing import delivery_frames, timing_capabilities
from ..video.graph import check_live, parse_resolution
from ..video.images import max_image_pixels, max_image_side
from ..video.runner import VideoRunner, main
from .compiler import compile_graph, fps, output_namespace, snapshot, steps, workflow_id
from .inputs import normalize
from .resources import ResourceProfile


class DwdRunner(VideoRunner):
    workflow = workflow_id
    model = DWD_MODEL
    input_namespace = 'comfy-bridge-dwd'
    output_namespace = output_namespace
    normalize = staticmethod(normalize)

    def __init__(self, api):
        config = api.settings['h3_dwd']
        super().__init__(api, config)
        self.profile = ResourceProfile(config['resource_limits'])
        snapshot_hash = snapshot()[0]['snapshot_sha256']
        limits = json.dumps(self.profile.limits, sort_keys=True, separators=(',', ':'))
        # Keep the version identity used by queued jobs from 0.27.0.
        self.version = sha256(f'{self.workflow}:2:{snapshot_hash}:{limits}'.encode()).hexdigest()

    def status_context(self, payload):
        width, height = parse_resolution(payload['resolution'])
        return {'width': width, 'height': height, 'frames': delivery_frames(payload), 'fps': fps, 'model': self.model,
                'generate_audio': payload['generate_audio']}

    def capabilities(self):
        return {'modes': dict.fromkeys(('first_frame', 'last_frame', 'first_and_last'), self.workflow),
                'output_audio': 'generated', 'generate_audio': {'default': True, 'sample_rate': 32000, 'channels': 2},
                **timing_capabilities(), 'steps': steps, **self.profile.capabilities()}

    def select(self, payload):
        return self.workflow

    def prepare_submission(self, payload, inputs):
        return self.profile.prepare(payload, inputs)

    def check_admission(self, payload):
        size = parse_resolution(payload['resolution'])
        count = delivery_frames(payload)
        if self.profile.estimate(size, count) is None:
            self.profile.reject(size, count)
        preparation = payload['preparation']
        if preparation['prepared_pixels'] > self.profile.pixel_budget(size, preparation['image_count']):
            raise WorkflowRejected('invalid_request', 'H3 DWD frame guides exceed the profile pixel budget')

    def validate_submission(self, payload, inputs):
        for picture in inputs.values():
            validate_png(picture, max_side=max_image_side, max_pixels=max_image_pixels)

    def compile_task(self, job, payload, paths):
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths.get('first_png'), payload['resolution'],
                             last=paths.get('last_png'), generate_audio=payload['generate_audio'],
                             length=delivery_frames(payload))

    @staticmethod
    def audio_policy(payload, inputs):
        return {'require_audio': True} if payload['generate_audio'] else {'require_audio': False, 'forbid_audio': True}

    @staticmethod
    def legacy_payload(normalized, stored):
        if not normalized['generate_audio'] and 'generate_audio' not in stored:
            return {key: value for key, value in normalized.items() if key != 'generate_audio'}
        return None

    def check_graph(self, graph):
        try:
            check_live(self.client, graph)
        except (KeyError, ValueError) as exc:
            raise WorkflowRejected('dwd_unavailable', str(exc)) from exc


if __name__ == '__main__':
    main(DwdRunner)
