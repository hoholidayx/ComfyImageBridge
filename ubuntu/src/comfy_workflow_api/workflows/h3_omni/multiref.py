"""Compile and run ordered image references with independent first and last guides."""
from hashlib import sha256

from ...backend import WorkflowRejected
from .compiler import compile_guided_graph, default_resolution
from .inputs import normalize_multiref, validate_references
from .runner import OmniRunner, main


workflow_id = 'h3-omni-multiref-hybrid-v1'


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
            raise WorkflowRejected('unknown_workflow', 'H3 Omni mixed references are not enabled on this Bridge')
        super().check_admission(payload)

    normalize = staticmethod(normalize_multiref)

    def compile_task(self, job, payload, paths):
        references = [paths[f'reference_png_{index}'] for index in range(payload['reference_count'])]
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths['first_png'], paths['last_png'],
                             references, payload.get('resolution', default_resolution))


if __name__ == '__main__':
    main(OmniMultirefRunner)
