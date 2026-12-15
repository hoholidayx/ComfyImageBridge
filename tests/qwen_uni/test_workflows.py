import copy
from itertools import product
import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from comfy_workflow_api import WorkflowAPI
from comfy_workflow_api.contract import CHATR, QWEN
from comfy_workflow_api.compiler import compile_graph, topology
from comfy_workflow_api._edit import parameters
from comfy_workflow_api.storage import read_json, write_json

from support.fixtures import FakeClient, ROOT


class WorkflowsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        for name in ("config", "workflows"):
            shutil.copytree(ROOT / name, self.root / name)
        settings = self.root/'config/settings.toml'
        settings.write_text(settings.read_text().replace('enabled = true', 'enabled = false'))
        self.client = FakeClient()
        self.api = WorkflowAPI(self.root, client=self.client)

    def tearDown(self):
        self.temporary.cleanup()

    def request(self, name):
        return read_json(ROOT / "examples" / name)

    def test_scoped_miopen_changes_only_edit_encoder(self):
        from comfy_workflow_api.platforms.windows_host import edit_encoder as SCOPED_EDIT_ENCODER
        self.enterContext(patch('comfy_workflow_api.workflows.image_models.host.edit_encoder', SCOPED_EDIT_ENCODER))
        aliases = [('qwen-image-2.1-edit', 'edit-single.json'), ('qwen-image-2.1-t2i', 't2i.json')]
        for alias, example in aliases:
            for model, preset in product((CHATR, QWEN), ('fast', 'quality')):
                with self.subTest(alias=alias, model=model, preset=preset):
                    def compile_with(enabled):
                        self.api.settings['qwen_image']['scoped_edit_miopen'] = enabled
                        with patch('comfy_workflow_api.seed_policy.secrets.randbits', return_value=99):
                            request = {**self.request(example), 'model': model, 'preset': preset}
                            request.pop('steps', None)
                            return self.api.compile(alias, request, ROOT/'examples')['prompt']
                    stock, scoped = compile_with(False), compile_with(True)
                    if alias.endswith('-edit'):
                        stock['474']['class_type'] = SCOPED_EDIT_ENCODER
                    self.assertEqual(stock, scoped)

    def test_scoped_miopen_missing_node_does_not_submit_or_upload(self):
        from comfy_workflow_api.backend import BackendUnavailable
        from comfy_workflow_api.platforms.windows_host import edit_encoder as SCOPED_EDIT_ENCODER
        self.enterContext(patch('comfy_workflow_api.workflows.image_models.host.edit_encoder', SCOPED_EDIT_ENCODER))
        self.api.settings['qwen_image']['scoped_edit_miopen'] = True
        original = self.client.request

        def request(path, *args, **kwargs):
            if path == '/object_info/' + SCOPED_EDIT_ENCODER:
                return {}
            return original(path, *args, **kwargs)

        with patch.object(self.client, 'request', side_effect=request), patch.object(self.client, 'upload') as upload:
            with self.assertRaisesRegex(BackendUnavailable, 'Qwen Edit MIOpen node'):
                self.api.submit('qwen-image-2.1-edit', self.request('edit-single.json'), ROOT/'examples')
        upload.assert_not_called()
        self.assertEqual(self.client.posts, 0)

    def test_edit_images_and_size_modes(self):
        request = self.request("edit-single.json")
        for count in (1, 2, 10):
            for mode in ({"mode": "follow_image"}, {"mode": "explicit", "width": 384, "height": 320},
                         {"mode": "aspect_ratio", "aspect_ratio": "9:16", "megapixels": 1}):
                request.update(images=["robot.png"]*count, output_size=mode)
                result = self.api.compile("qwen-image-2.1-edit", request, ROOT / "examples")
                graph = result["prompt"]
                encoder = next(n for n in graph.values() if n["class_type"] == "TextEncodeQwenImage21")
                keys = [k for k in encoder["inputs"] if k.startswith("images.")]
                self.assertEqual(keys, [f"images.image_{i}" for i in range(1, count+1)])
                for i in range(1, count+1):
                    self.assertEqual(encoder["inputs"][f"images.image_{i}"], [f"input_{i}", 0])
                self.assertEqual(graph["468"]["inputs"]["switch"], mode["mode"] != "follow_image")
        for count in (0, 11):
            request["images"] = ["robot.png"] * count
            with self.assertRaises(ValueError):
                self.api.compile("qwen-image-2.1-edit", request, ROOT / "examples")

    def test_t2i_uses_edit_graph_and_injects_parameters(self):
        request = self.request("t2i.json")
        request.update(model=QWEN, prompt="NEW PROMPT", seed=123, preset='quality', steps=40)
        graph = self.api.compile("qwen-image-2.1-t2i", request)["prompt"]
        self.assertFalse(any(n["class_type"] in ("LoadImage", "TextGenerate") for n in graph.values()))
        self.assertEqual(graph["474"]["inputs"]["prompt"], "NEW PROMPT")
        self.assertEqual(graph["458"]["inputs"]["seed"], 123)
        self.assertEqual(graph["458"]["inputs"]["steps"], 40)
        self.assertFalse(graph['485']['inputs']['switch'])

    def test_shared_loaders_and_stable_lora_branch(self):
        request = self.request('t2i.json') | {'model': QWEN}
        request.pop('steps', None)
        fast = self.api.compile('qwen-image-2.1-t2i', request)['prompt']
        plain = self.api.compile('qwen-image-2.1-t2i', {**request, 'preset': 'quality'})['prompt']
        edit = self.api.compile('qwen-image-2.1-edit', self.request('edit-single.json') | {'model': QWEN}, ROOT/'examples')['prompt']
        for node in ('451', '453', '454', '479', '469', '495'):
            self.assertEqual(fast[node], plain[node])
            self.assertEqual(fast[node], edit[node])
        self.assertEqual(fast['458']['inputs']['model'], ['485', 0])
        self.assertEqual(fast['485']['inputs']['on_true'], ['469', 0])
        self.assertEqual(fast['469']['inputs']['model'], ['479', 0])
        self.assertEqual(fast['485']['inputs']['on_false'], ['495', 0])

    def test_uni_presets_only_change_steps_and_lora_for_generation_and_edit(self):
        modes = [{'mode': 'explicit', 'width': 576, 'height': 1024},
                 {'mode': 'aspect_ratio', 'aspect_ratio': '9:16', 'megapixels': .2}]
        for alias, example in [('qwen-image-2.1-t2i', 't2i.json'), ('qwen-image-2.1-edit', 'edit-single.json')]:
            for mode in modes + ([{'mode': 'follow_image'}] if alias.endswith('edit') else []):
                with self.subTest(alias=alias, mode=mode):
                    request = {**self.request(example), 'seed': 42, 'output_size': mode, 'model': QWEN}
                    with patch('comfy_workflow_api.seed_policy.secrets.randbits', return_value=99):
                        fast, quality = [self.api.compile(alias, {**request, 'preset': preset}, ROOT/'examples')['prompt']
                                         for preset in ('fast', 'quality')]
                    for graph, steps, use_lora in [(fast, 6, True), (quality, 40, False)]:
                        self.assertEqual(graph['458']['class_type'], 'KSampler')
                        inputs = graph['458']['inputs']
                        self.assertEqual((inputs['seed'], inputs['cfg'], inputs['sampler_name'], inputs['scheduler'],
                                          inputs['denoise']), (99 if alias.endswith('edit') else 42, 1, 'euler', 'simple', 1))
                        self.assertEqual(inputs.pop('steps'), steps)
                        self.assertIs(graph['485']['inputs'].pop('switch'), use_lora)
                    self.assertEqual(fast, quality)

    def test_fast_receipt_records_native_sampler_and_recovers_request(self):
        task = self.api.submit('qwen-image-2.1-t2i', self.request('t2i.json') | {'model': QWEN})
        directory = self.api._directory(task['task_id'])
        config = read_json(directory/'sampling.json')
        self.assertEqual((config['sampler_class'], config['scheduler'], config['steps'], config['use_lora']),
                         ('KSampler', 'simple', 6, True))
        state = read_json(directory/'task.json')
        state.pop('request_used')
        write_json(directory/'task.json', state)
        self.client.complete = True
        result = self.api.fetch(task['task_id'])
        self.assertEqual(result['request_used']['steps'], 6)
        self.assertEqual(result['sampling_config'], config)

    def test_fast_requires_the_verified_six_step_lora(self):
        snapshot, _ = self.api._snapshot('qwen-image-2.1-t2i', QWEN)
        subgraph = snapshot['definitions']['subgraphs'][0]
        next(node for node in subgraph['nodes'] if node['id'] == 479)['widgets_values_named']['lora_name'] = 'other.safetensors'
        with self.assertRaisesRegex(ValueError, 'Unsupported fast LoRA'):
            compile_graph('qwen-image-2.1-t2i', snapshot, self.request('t2i.json') | {'model': QWEN})

    def test_sync_keeps_one_uni_graph_for_both_aliases(self):
        self.api.settings['qwen_image']['default_preset'] = 'quality'
        snapshot, entry = self.api._snapshot('qwen-image-2.1-edit')
        parent, _, defaults = parameters(snapshot)
        self.assertEqual((defaults['steps'], defaults['use_lora']), (40, False))
        previous = self.root / entry['path']
        legacy = self.root / 'workflows/snapshots/qwen-image-2.1-edit' / (entry['sha256'] + '.json')
        write_json(legacy, snapshot)
        parent['title'] = 'Updated uni'
        calls = []
        def workflow(name):
            calls.append(name)
            return snapshot
        self.client.workflow = workflow
        for _ in range(2):
            manifest = self.api.sync_workflows()
            self.assertEqual(len({item['path'] for item in manifest.values()}), 1)
            for alias in manifest:
                self.assertEqual(self.api._snapshot(alias)[0], snapshot)
        self.assertEqual(calls, ['qwen-image-2.1-unified.json'] * 2)
        self.assertFalse(previous.exists())
        self.assertFalse(legacy.exists())
        self.assertEqual(self.api.sync_workflows(), manifest)
        current = self.root / manifest['qwen-image-2.1-edit']['path']
        self.assertEqual(list((self.root/'workflows/snapshots').rglob('*.json')), [current])

    def test_quality_edit_batch_preserves_40_in_children_and_receipts(self):
        request={**self.request('edit-single.json'),'model':QWEN,'preset':'quality','seed':0}
        with patch('comfy_workflow_api.seed_policy.secrets.randbits', side_effect=[500, 501, 502]):
            batch=self.api.submit_batch('qwen-image-2.1-edit',request,count=2,request_dir=ROOT/'examples')
        self.assertEqual(batch['request_used']['steps'],40)
        for index, child in enumerate(batch['children']):
            directory=self.api._directory(child['task_id'])
            state=read_json(directory/'task.json')
            effective=read_json(directory/'effective-request.json')
            graph=read_json(directory/'prompt.json')
            self.assertEqual(state['request_used']['steps'],40)
            self.assertEqual((effective['steps'],effective['seed'],effective['use_lora']),(40,501+index,False))
            self.assertEqual(child['seed_used'],effective['seed'])
            self.assertEqual(graph['458']['inputs']['steps'],40)
            self.assertFalse(graph['485']['inputs']['switch'])

    def test_bad_request_does_not_create_task(self):
        request = self.request("t2i.json")
        request["steps"] = -1
        with self.assertRaises(ValueError):
            self.api.submit("qwen-image-2.1-t2i", request)
        self.assertEqual(self.client.posts, 0)
        self.assertFalse((self.root / "data/runs").exists())

    def test_lost_response_is_recovered_without_resubmission(self):
        self.client.lost = True
        with self.assertRaises(RuntimeError):
            self.api.submit("qwen-image-2.1-t2i", self.request("t2i.json"))
        directory = next((self.root / "data/runs").iterdir())
        state = read_json(directory / "task.json")
        self.assertEqual(state["state"], "submission_uncertain")
        resumed = WorkflowAPI(self.root, client=self.client)
        self.assertEqual(resumed.status(state["task_id"])["state"], "queued")
        with self.assertRaises(TimeoutError):
            resumed.wait(state["task_id"], timeout=0)
        self.assertEqual(resumed.status(state["task_id"])["state"], "queued")
        self.client.complete = True
        resumed.wait(state["task_id"], timeout=0)
        result = resumed.fetch(state["task_id"])
        self.assertEqual(result["outputs"][0]["width"], 320)
        self.assertEqual(self.client.posts, 1)

    def test_explicit_rejection_is_failed(self):
        self.client.reject = True
        with self.assertRaises(RuntimeError):
            self.api.submit("qwen-image-2.1-t2i", self.request("t2i.json"))
        state = read_json(next((self.root / "data/runs").iterdir()) / "task.json")
        self.assertEqual(state["state"], "failed")
        self.assertEqual(self.client.posts, 1)

    def test_model_discovery_matches_fixed_sampling_and_configured_default(self):
        listing = self.api.list_workflows()
        self.assertEqual(listing['default_model'], CHATR)
        models = listing['qwen_models']
        self.assertEqual(set(models), {CHATR, QWEN})
        self.assertEqual(models[CHATR]['default_preset'], 'fast')
        self.assertEqual(models[QWEN]['default_preset'], 'quality')
        for model, info in models.items():
            self.assertEqual(set(info['presets']), {'fast', 'quality'})
            for preset, settings in info['presets'].items():
                result = self.api.compile('qwen-image-2.1-t2i', dict(prompt='cube', model=model, preset=preset))
                self.assertEqual(info['source'], result['snapshot']['source'])
                self.assertEqual(settings, {k: result['request_used'][k] for k in settings})
        self.api.settings['qwen_image']['default_model'] = QWEN
        self.assertEqual(self.api.list_workflows()['default_model'], QWEN)
        self.assertEqual(self.api.compile('qwen-image-2.1-t2i', {'prompt': 'cube'})['request_used']['steps'], 40)

    def test_chatr_defaults_and_fixed_fallback(self):
        for alias, example in [('qwen-image-2.1-t2i', 't2i.json'), ('qwen-image-2.1-edit', 'edit-single.json')]:
            request = self.request(example)
            request.pop('preset')
            request['output_size'] = dict(mode='explicit', width=832, height=1248)
            result = self.api.compile(alias, request, ROOT/'examples')
            graph = result['prompt']
            self.assertEqual(result['snapshot']['source'], 'ChatR-Omni-90K-8step-test.json')
            self.assertEqual(graph['458']['inputs']['model'], ['496', 0])
            self.assertEqual(graph['458']['inputs']['steps'], 8)
            self.assertEqual(graph['496']['inputs'], dict(max_shift=0.6935483870967742, base_shift=.5,
                                                        width=832, height=1248, model=['485', 0]))
            self.assertEqual(graph['479']['inputs']['strength_model'], 1)
            self.assertEqual(graph['485']['inputs']['on_true'], ['469', 0])
            self.assertEqual(graph['469']['inputs']['model'], ['479', 0])
            self.assertIn('step90000', graph['451']['inputs']['unet_name'])
            for preset, steps in [('fast', 6), ('quality', 40)]:
                old = self.api.compile(alias, {**request, 'model': QWEN, 'preset': preset}, ROOT/'examples')['prompt']
                self.assertNotIn('496', old)
                self.assertEqual(old['458']['inputs']['steps'], steps)
                self.assertNotEqual(old['451'], graph['451'])

    def test_both_chatr_profiles_use_same_90k_weights_and_separate_cache_paths(self):
        for alias, example in [('qwen-image-2.1-t2i', 't2i.json'), ('qwen-image-2.1-edit', 'edit-single.json')]:
            request = self.request(example) | {'model': CHATR, 'seed': 42}
            with patch('comfy_workflow_api.seed_policy.secrets.randbits', return_value=99):
                fast, quality = [self.api.compile(alias, request | {'preset': p}, ROOT/'examples')
                                 for p in ('fast', 'quality')]
            self.assertEqual(fast['snapshot'], quality['snapshot'])
            for result, cfg, steps, accelerated in ((fast, 1, 8, True), (quality, 5, 35, False)):
                graph = result['prompt']
                self.assertIn('step90000', graph['451']['inputs']['unet_name'])
                self.assertEqual(graph['495']['inputs']['model'], ['451', 0])
                self.assertEqual(graph['485']['inputs']['on_false'], ['495', 0])
                self.assertIs(graph['485']['inputs'].pop('switch'), accelerated)
                sampler = graph['458']['inputs']
                self.assertEqual((sampler.pop('steps'), sampler.pop('cfg')), (steps, cfg))
                self.assertEqual((sampler['model'], sampler['sampler_name'], sampler['scheduler']),
                                 (['496', 0], 'euler', 'simple'))
                self.assertEqual(sampler['negative'], ['474', 1])
                self.assertEqual(graph['474']['inputs']['negative_prompt'], '')
            self.assertEqual(fast['prompt'], quality['prompt'])

    def test_chatr_integrity_and_profile_isolation(self):
        alias = 'qwen-image-2.1-t2i'
        snapshot, entry = self.api._snapshot(alias)
        self.client.workflow = lambda name: copy.deepcopy(snapshot)
        self.api.sync_workflows()
        self.assertEqual(self.api._snapshot(alias, QWEN)[1]['source'], 'qwen-image-2.1-unified.json')
        lora = next(n for n in snapshot['definitions']['subgraphs'][0]['nodes'] if n['id'] == 479)
        lora['widgets_values_named']['strength_model'] = .5
        with self.assertRaisesRegex(ValueError, 'ChatR'):
            compile_graph(alias, snapshot, {'prompt': 'cube', 'output_size': dict(mode='explicit', width=512, height=512)})
        with self.assertRaisesRegex(ValueError, 'ChatR'):
            self.api.sync_workflows()
        self.api._snapshot(alias)
        write_json(self.root/entry['path'], snapshot)
        with self.assertRaisesRegex(ValueError, 'integrity'):
            self.api.compile(alias, {'prompt': 'cube'})
        self.api.settings['qwen_image']['default_preset'] = 'quality'
        self.assertEqual(self.api.compile(alias, {'prompt': 'cube'})['request_used']['steps'], 40)

    def test_corrupt_snapshot_rejected(self):
        manifest = read_json(self.root / "workflows/manifest.json")
        path = self.root / manifest["qwen-image-2.1-t2i"]["path"]
        snapshot = read_json(path)
        snapshot["nodes"][0]["type"] = "UnknownNode"
        write_json(path, snapshot)
        with self.assertRaises(ValueError):
            self.api.compile("qwen-image-2.1-t2i", self.request("t2i.json") | {"model": QWEN})

    def test_compile_does_not_change_snapshot(self):
        snapshot, _ = self.api._snapshot("qwen-image-2.1-t2i", CHATR)
        original = copy.deepcopy(snapshot)
        compile_graph("qwen-image-2.1-t2i", snapshot, self.request("t2i.json"))
        self.assertEqual(snapshot, original)
        changed = copy.deepcopy(snapshot)
        changed["nodes"][0]["mode"] = 4
        self.assertNotEqual(topology(changed), topology(snapshot))

    def test_dynamic_socket_order_does_not_change_topology(self):
        snapshot, _ = self.api._snapshot("qwen-image-2.1-edit")
        changed = copy.deepcopy(snapshot)
        sg = changed["definitions"]["subgraphs"][0]
        node = next(n for n in sg["nodes"] if n["type"] == "TextEncodeQwenImage21")
        old_inputs = node["inputs"][:]
        node["inputs"] = list(reversed(old_inputs))
        for link in sg["links"]:
            if link["target_id"] == node["id"]:
                link["target_slot"] = len(old_inputs) - 1 - link["target_slot"]
        self.assertEqual(topology(changed), topology(snapshot))

    def test_unknown_sync_does_not_replace_manifest(self):
        before = (self.root / "workflows/manifest.json").read_bytes()
        snapshot, _ = self.api._snapshot("qwen-image-2.1-t2i")
        snapshot["nodes"][0]["type"] = "UnknownNode"
        self.client.workflow = lambda _: snapshot
        with self.assertRaises(ValueError):
            self.api.sync_workflows()
        self.assertEqual((self.root / "workflows/manifest.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
