"""H3 DWD adapter for the native video queue."""
from hashlib import sha256
import json

from ...backend import WorkflowRejected
from ...media_input import validate_png
from ..video import DWD_MODEL
from ..video.graph import check_live, parse_resolution
from ..video.images import max_image_pixels, max_image_side
from ..video.runner import VideoRunner, main
from .compiler import compile_graph, fps, frames, output_namespace, snapshot, steps, workflow_id
from .inputs import normalize, unsupported_resolution
from .resources import ResourceProfile


class DwdRunner(VideoRunner):
    workflow = workflow_id
    model = DWD_MODEL
    input_namespace = 'comfy-bridge-dwd'
    output_namespace = output_namespace
    forbid_audio = True
    normalize = staticmethod(normalize)

    def __init__(self, api):
        config = api.settings['h3_dwd']
        super().__init__(api, config)
        self.profile = ResourceProfile(config['resource_limits'])
        snapshot_hash = snapshot()[0]['snapshot_sha256']
        limits = json.dumps(self.profile.limits, sort_keys=True, separators=(',', ':'))
        self.version = sha256(f'{self.workflow}:1:{snapshot_hash}:{limits}'.encode()).hexdigest()

    def status_context(self, payload):
        width, height = parse_resolution(payload['resolution'])
        return {'width': width, 'height': height, 'frames': frames, 'fps': fps, 'model': self.model}

    def capabilities(self):
        return {'modes': {'first_frame': self.workflow}, 'output_audio': 'silent', 'frames': frames,
                'fps': fps, 'steps': steps, **self.profile.capabilities()}

    def select(self, payload):
        return self.workflow

    def prepare_submission(self, payload, inputs):
        return self.profile.prepare(payload, inputs)

    def check_admission(self, payload):
        resolution = payload['resolution']
        if resolution not in self.profile.limits:
            raise unsupported_resolution(resolution, self.profile.limits)
        if payload['preparation']['prepared_pixels'] > self.profile.pixel_budget(resolution):
            raise WorkflowRejected('invalid_request', 'H3 DWD first frame exceeds the profile pixel budget')

    def validate_submission(self, payload, inputs):
        validate_png(inputs['first_png'], max_side=max_image_side, max_pixels=max_image_pixels)

    def compile_task(self, job, payload, paths):
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths['first_png'], payload['resolution'])

    @staticmethod
    def requires_audio(inputs):
        return False

    def check_graph(self, graph):
        try:
            check_live(self.client, graph)
        except (KeyError, ValueError) as exc:
            raise WorkflowRejected('dwd_unavailable', str(exc)) from exc


if __name__ == '__main__':
    main(DwdRunner)
