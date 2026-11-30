"""Compile and run ordered image references with independent first and last guides."""
from hashlib import sha256
import re

from ...gateway.jobs import JobError
from .compiler import compile_guided_graph, default_resolution, normalize_resolution
from .runner import OmniRunner, decode_omni_pngs, main


workflow_id = 'h3-omni-multiref-hybrid-v1'
max_references = 9


def validate_references(prompt, count):
    if not 1 <= count <= max_references:
        raise ValueError('H3 Omni Hybrid requires 1–9 ordered reference images')
    pictures = {str(index) for index in range(1, count + 1)}
    if any(value.lstrip('0') not in pictures for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)):
        raise ValueError(f'H3 Omni Hybrid provides <Picture 1> through <Picture {count}>')


def compile_graph(task_id, prompt, seed, first, last, references, resolution=default_resolution):
    graph = compile_guided_graph(task_id, prompt, seed, first, last, references, resolution=resolution)
    validate_references(prompt, len(references))
    inputs = graph['136']['inputs']
    for index, path in enumerate(references):
        loader = str(1000 + index)
        graph[loader] = {'class_type': 'LoadImage', 'inputs': {'image': path}}
        inputs[f'ref_images.ref_image_{index}'] = [loader, 0]
    return graph


class OmniMultirefRunner(OmniRunner):
    workflow = workflow_id

    def __init__(self, api):
        super().__init__(api)
        self.enabled = api.settings['omni'].get('multiref_enabled', False)

    def _legacy_version(self, snapshot_hash):
        return sha256(f'{self.workflow}:{snapshot_hash}'.encode('ascii')).hexdigest()

    def check_admission(self, payload):
        if not self.enabled:
            raise JobError(400, 'unknown_workflow', 'H3 Omni mixed references are not enabled on this Bridge')
        super().check_admission(payload)

    @staticmethod
    def normalize(payload):
        required = {'prompt', 'first_frame', 'last_frame', 'reference_images'}
        if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - {'resolution'}:
            raise ValueError('Expected prompt, first_frame, last_frame and reference_images')
        prompt = payload['prompt']
        references = payload['reference_images']
        if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
            raise ValueError('H3 Omni Hybrid requires a prompt up to 8000 characters')
        if not isinstance(references, list):
            raise ValueError('Expected an ordered array of PNG references')
        prompt = prompt.strip()
        validate_references(prompt, len(references))
        images = (payload['first_frame'], payload['last_frame'], *references)
        if not all(isinstance(image, str) for image in images):
            raise ValueError('Expected base64 PNG guides and references')
        normalized = {'prompt': prompt, 'reference_count': len(references), **normalize_resolution(payload)}
        first, last, *decoded = decode_omni_pngs(images)
        inputs = {'first_png': first, 'last_png': last}
        inputs.update((f'reference_png_{index}', data) for index, data in enumerate(decoded))
        return normalized, inputs

    def compile_task(self, job, payload, paths):
        references = [paths[f'reference_png_{index}'] for index in range(payload['reference_count'])]
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths['first_png'], paths['last_png'],
                             references, payload.get('resolution', default_resolution))


if __name__ == '__main__':
    main(OmniMultirefRunner)
