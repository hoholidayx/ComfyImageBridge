"""Install a synthetic backend only inside isolated test subprocesses."""
from contextlib import nullcontext
import hashlib
from pathlib import Path
from unittest.mock import Mock

from comfy_workflow_api import api
from comfy_workflow_api.backend import GenerationRuntime
from support.fixtures import FakeComfyUI


def install(directory):
    class Backend(FakeComfyUI):
        def request(self, path, method='GET', body=None, **options):
            if path == '/prompt':
                with (directory/'posts').open('a') as log:
                    print(body['prompt_id'], file=log)
            if path.startswith('/history/') and (directory/'finish').exists():
                self.complete(prompt_id=path.rsplit('/', 1)[1])
            return super().request(path, method, body, **options)

        def upload(self, path, task_id, index):
            with (directory/'uploads').open('a') as log:
                print(hashlib.sha256(Path(path).read_bytes()).hexdigest(), file=log)
            return super().upload(path, task_id, index)

    class FixtureAPI(api.WorkflowAPI):
        def __init__(self, root, base_url):
            if Path(root).resolve() != directory or base_url != 'http://127.0.0.1:1':
                raise ValueError('Synthetic API requires its isolated checkout and loopback fixture URL')
            runtime = Mock(spec=GenerationRuntime)
            runtime.submitting.side_effect = lambda *_: nullcontext('fixture-instance')
            runtime.accepting.side_effect = lambda *_: nullcontext()
            runtime.fetching.side_effect = lambda *_: nullcontext()
            runtime.retired.return_value = None
            super().__init__(root, base_url, client=Backend(), runtime_factory=lambda _: runtime)

    api.WorkflowAPI = FixtureAPI
