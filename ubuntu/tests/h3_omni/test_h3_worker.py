from contextlib import nullcontext
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from comfy_workflow_api.storage import read_json, write_json
from comfy_workflow_api.workflows.h3_omni.compiler import compile_graph, snapshot


class OmniSnapshotTests(unittest.TestCase):
    def test_installed_graph_keeps_verified_hybrid_mapping(self):
        manifest, _ = snapshot()
        task_id = str(uuid4())
        graph = compile_graph(task_id, 'A blue cube <Picture 1>', 7, 'input/first.png', 'input/last.png')
        self.assertEqual(graph['1000']['inputs'], graph['1090']['inputs'])
        self.assertEqual(graph['1091']['inputs']['image'], 'input/last.png')
        self.assertEqual(graph['126']['inputs']['conditioning'], ['1101', 0])
        self.assertEqual(graph['129']['inputs']['noise_seed'], 7)
        self.assertEqual(graph['136']['inputs']['length'], manifest['frames'])
        self.assertEqual(graph['92']['inputs']['filename_prefix'], f'video/comfy-bridge-omni/{task_id}/clip')
        with self.assertRaises(ValueError):
            compile_graph(task_id, 'Missing <Picture 2>', 1, 'input/first.png', 'input/last.png')


@unittest.skipUnless(find_spec('mcp') is not None, 'requires the optional mcp extra')
class OmniWorkerTests(unittest.TestCase):
    def test_lost_submission_response_reconciles_once(self):
        from comfy_workflow_api.workflows.h3_omni.runner import OmniRunner

        task_id = str(uuid4())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            api = Mock()
            api.data = root
            api.settings = {'omni': {'gpu_pci': '0000:03:00.0'}, 'wait_timeout': 1}
            api.runtime.submitting.side_effect = lambda *args: nullcontext()
            runner = OmniRunner(api)
            runner.pci = root / 'pci'
            runner.pci.mkdir()
            (runner.pci / 'mem_info_vram_total').write_text('24000')
            used = runner.pci / 'mem_info_vram_used'
            used.write_text('7000')
            runner._require_ready = Mock(return_value={'MemAvailable': 2**30})
            runner.client.upload.side_effect = lambda source, task, name, namespace: f'{namespace}/{task}/{name}.png'
            source = b'fixture'
            filename = sha256(source).hexdigest() + '.png'
            scope = runner.scope(task_id)
            scope.mkdir()
            (scope / filename).write_bytes(source)
            graph = {'92': {}}
            write_json(scope / 'graph.json', graph)
            write_json(scope / 'receipt.json', {
                'state': 'staged', 'template_version': runner.version,
                'graph_sha256': sha256(b'{"92":{}}').hexdigest(), 'inputs': [filename, filename],
            })

            def request(path, method='GET', body=None, **options):
                if path.startswith('/view?'):
                    return source
                if path == '/prompt':
                    self.assertFalse((scope / 'resources.json').exists())
                    used.write_text('17000')
                    raise TimeoutError('ack lost after enqueue')
                if path.startswith('/history/'):
                    return {task_id: {'status': {'status_str': 'success', 'completed': True}, 'outputs': {'92': {'videos': [
                        {'type': 'output', 'subfolder': f'video/comfy-bridge-omni/{task_id}', 'filename': 'clip_001.mp4'},
                    ]}}}}
                raise AssertionError(path)

            runner.client.request.side_effect = request
            with patch('comfy_workflow_api.operations.hardware.thermal_guard.sample', return_value={
                'monotonic_s': 0, 'temperatures': {'junction': 60, 'edge': 50}, 'thermal_fresh': True,
                'MemAvailable': 2**30,
            }):
                runner.worker(task_id)
            self.assertEqual(runner.status(task_id)['state'], 'collecting')
            self.assertEqual(sum(call.args[0] == '/prompt' for call in runner.client.request.call_args_list), 1)
            resources = read_json(scope / 'resources.json')
            self.assertEqual(resources['vram_before_bytes'], 7000)
            self.assertGreaterEqual(resources['vram_peak_bytes'], 7000)
            self.assertEqual(resources['vram_total_bytes'], 24000)
            self.assertEqual(resources['mem_available_min_bytes'], 2**30)
            self.assertGreaterEqual(resources['vram_sample_count'], 1)
            api.runtime.ticket.assert_any_call(task_id, remove=True)
