"""Compile and run mixed references with independent first and last guides."""
from hashlib import sha256

from ...backend import BackendUnavailable, WorkflowRejected
from ...settings import service_paths
from .compiler import compile_guided_graph, default_dimensions, default_resolution, parse_resolution, validate_input_path
from .inputs import normalize_multiref, validate_references
from .reference_media import ReferenceInspectorUnavailable, verify_reference_mp4
from .runner import OmniRunner, main


workflow_id = 'h3-omni-multiref-hybrid-v1'


def compile_graph(task_id, prompt, seed, first, last, references, resolution=default_resolution, *,
                  reference_video=None, reference_audio=None):
    if first is None and last is None:
        raise ValueError('H3 Omni requires a first frame or a last frame')
    has_video, has_audio = reference_video is not None, reference_audio is not None
    if has_video or has_audio:
        if first is None or last is None:
            raise ValueError('H3 Omni audio and video references require both frame guides')
        if parse_resolution(resolution) != default_dimensions:
            raise ValueError(f'H3 Omni audio and video references require {default_resolution}')
    graph = compile_guided_graph(task_id, prompt, seed, first, last, references, resolution=resolution)
    validate_references(prompt, len(references), has_video=has_video, has_audio=has_audio)
    inputs = graph['136']['inputs']
    for index, path in enumerate(references):
        loader = str(1000 + index)
        graph[loader] = {'class_type': 'LoadImage', 'inputs': {'image': path}}
        inputs[f'ref_images.ref_image_{index}'] = [loader, 0]
    attach_media(graph, reference_video, reference_audio)
    return graph


def attach_media(graph, reference_video, reference_audio):
    inputs = graph['136']['inputs']
    if reference_video is not None:
        validate_input_path(reference_video, '.mp4')
        graph['1120'] = {'class_type': 'LoadVideo', 'inputs': {'file': reference_video}}
        graph['1121'] = {'class_type': 'GetVideoComponents', 'inputs': {'video': ['1120', 0]}}
        inputs['ref_videos.ref_video_0'] = ['1121', 0]
    if reference_audio is not None:
        validate_input_path(reference_audio, '.wav')
        graph['1130'] = {'class_type': 'LoadAudio', 'inputs': {'audio': reference_audio}}
        inputs['ref_audios.ref_audio_0'] = ['1130', 0]


class OmniMultirefRunner(OmniRunner):
    workflow = workflow_id
    compiler_revision = 3
    previous_compiler_revisions = (1, 2)

    def __init__(self, api):
        super().__init__(api)
        self.enabled = api.settings['omni'].get('multiref_enabled', False)
        self.av_references_enabled = api.settings['omni'].get('av_references_enabled', False)

    def _legacy_version(self, snapshot_hash):
        return sha256(f'{self.workflow}:{snapshot_hash}'.encode('ascii')).hexdigest()

    def require_enabled(self):
        if not self.enabled:
            raise WorkflowRejected('unknown_workflow', 'H3 Omni mixed references are not enabled on this Bridge')

    def prepare_submission(self, payload, inputs):
        self.require_enabled()
        return super().prepare_submission(payload, inputs)

    def check_admission(self, payload):
        self.require_enabled()
        super().check_admission(payload)
        if payload.get('has_video_reference') or payload.get('has_audio_reference'):
            if not self.av_references_enabled:
                raise WorkflowRejected('invalid_request', 'H3 Omni audio and video references are disabled')
            if payload.get('resolution', default_resolution) != default_resolution:
                raise WorkflowRejected('invalid_request', f'H3 Omni audio and video references require {default_resolution}')

    normalize = staticmethod(normalize_multiref)

    def validate_inputs(self, inputs):
        super().validate_inputs(inputs)
        if 'reference_mp4' in inputs:
            comfy, _, _ = service_paths(self.api.root, self.api.settings)
            try:
                verify_reference_mp4(inputs['reference_mp4'], comfy / '.venv/bin/python')
            except ReferenceInspectorUnavailable as exc:
                raise BackendUnavailable(str(exc)) from exc

    def compile_task(self, job, payload, paths):
        references = [paths[f'reference_png_{index}'] for index in range(payload['reference_count'])]
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths.get('first_png'), paths.get('last_png'),
                             references, payload.get('resolution', default_resolution),
                             reference_video=paths.get('reference_mp4'), reference_audio=paths.get('reference_wav'))


if __name__ == '__main__':
    main(OmniMultirefRunner)
