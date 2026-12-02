"""Offline coverage of the shared thermal sensor, lifecycle and cancellation gate."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from comfy_workflow_api.backend import ThermalPaused
from comfy_workflow_api.operations.comfyui import readiness, thermal_monitor
from comfy_workflow_api.operations.hardware.thermal_guard import ThermalWindow, sample
from comfy_workflow_api.operations.power import cycle, gate
from comfy_workflow_api.storage import read_json, write_json


PCI = '0000:03:00.0'


class ThermalWindowTest(unittest.TestCase):
    def test_requires_simultaneous_conditions_for_strictly_more_than_ten_seconds(self):
        for hotspot, fan in ((100, 90), (101, 79.99), (None, 100), (101, None)):
            window = ThermalWindow()
            self.assertFalse(any(window.observe(at, hotspot, fan) for at in range(25)))
        window = ThermalWindow()
        self.assertFalse(any(window.observe(at, 100.01, 80) for at in range(11)))
        self.assertTrue(window.observe(11, 100.01, 80))

    def test_missing_data_and_sampling_gap_reset_the_hot_window(self):
        window = ThermalWindow()
        for at in range(10):
            self.assertFalse(window.observe(at, 101, 81))
        self.assertFalse(window.observe(10, 104, None))
        for at in range(11, 21):
            self.assertFalse(window.observe(at, 101, 81))
        for at in range(24, 35):
            self.assertFalse(window.observe(at, 101, 81))
        self.assertTrue(window.observe(35, 101, 81))

    def test_cooldown_requires_both_signals_and_three_consecutive_samples(self):
        window = ThermalWindow(cooling=True)
        for at, hotspot, fan in ((0, 96, 79), (1, 97, 79), (2, 96, 79), (3, 96, 80),
                                 (4, 96, 79), (5, None, 79), (6, 96, 79), (7, 96, 79)):
            self.assertTrue(window.observe(at, hotspot, fan))
        self.assertFalse(window.observe(8, 96, 79))
        for at in range(9, 1009):
            window.observe(at, 50, 10)
        self.assertEqual(len(window.recent), 32)
        self.assertEqual(window.recent[0][0], 977)

    def test_reads_hotspot_label_and_amd_pwm(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sensor = root / PCI / 'hwmon/hwmon2'
        sensor.mkdir(parents=True)
        for name, value in {'name': 'amdgpu', 'temp2_label': 'junction', 'temp2_input': '100050',
                            'pwm1': '204', 'temp1_label': 'edge', 'temp1_input': '117000'}.items():
            (sensor / name).write_text(value)
        self.assertEqual(sample(PCI, devices=root), {'pci': PCI, 'hotspot_c': 100.05, 'fan_pwm_percent': 80})
        (sensor / 'pwm1').write_text('256')
        self.assertIsNone(sample(PCI, devices=root)['fan_pwm_percent'])


class ThermalMonitorTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        client = Mock(base_url='http://127.0.0.1:8188')
        self.api = SimpleNamespace(root=root, data=root / 'data', client=client, settings={
            'base_url': client.base_url, 'wait_timeout': 1200, 'environment_monitor': {'gpu_pci': PCI},
        })
        self.home = self.api.data / 'comfyui-service/thermal'
        self.client = client
        self.service = self.api.data / 'comfyui-service/state.json'
        write_json(self.service, {'service_instance_id': 'instance', 'phase': 'running'})
        self.enterContext(patch.object(gate, 'boot_id', return_value='boot'))
        self.enterContext(patch.object(gate, 'resume_offset', return_value=0))

    def enrol(self, kind='image', *, instance='instance'):
        task, prompt = str(uuid4()), str(uuid4())
        scope = self.api.data / thermal_monitor._SCOPES[kind] / task
        scope.mkdir(parents=True)
        write_json(self.service, {'service_instance_id': instance, 'phase': 'running'})
        with patch.object(readiness, 'known_members', return_value={1: {}}), \
             patch.object(thermal_monitor, 'ensure_observer') as ensure:
            thermal_monitor.register(self.api, kind, task, prompt, instance)
        ensure.assert_called_once_with(self.api)
        write_json(self.service, {'service_instance_id': 'instance', 'phase': 'running'})
        return prompt, scope

    def test_remote_sdk_target_is_outside_thermal_registration(self):
        self.client.base_url = self.api.settings['base_url'] = 'http://comfy.example.test:8188'
        with patch.object(thermal_monitor, 'ensure_observer') as ensure:
            thermal_monitor.register(self.api, 'image', str(uuid4()), str(uuid4()), 'instance')
        ensure.assert_not_called()
        self.assertFalse(self.home.exists())

    def test_only_current_registered_running_prompt_is_cancelled_once(self):
        image, image_scope = self.enrol()
        video, video_scope = self.enrol('omni')
        old, old_scope = self.enrol(instance='retired')
        foreign = str(uuid4())
        queue = {'queue_running': [[0, image], [1, foreign], [2, old]], 'queue_pending': [[3, video]]}
        self.client.request.side_effect = lambda path, *_: queue if path == '/queue' else {'cancelled': True}
        trigger = {'hotspot_c': 102, 'fan_pwm_percent': 80, 'seconds': 11}
        write_json(self.home / 'state.json', {'cooling': True, 'trigger': trigger})
        with patch.object(thermal_monitor, '_owned_listener', return_value=True):
            thermal_monitor.reconcile(self.api, self.client, 8188)
            thermal_monitor.reconcile(self.api, self.client, 8188)
        posts = [call.args for call in self.client.request.call_args_list if len(call.args) > 1]
        self.assertEqual(posts, [('/api/jobs/' + image + '/cancel', 'POST', {})])
        self.assertEqual(read_json(image_scope / 'thermal-stop.json')['thermal'], trigger)
        for scope in (video_scope, old_scope):
            self.assertFalse((scope / 'thermal-stop.json').exists())

    def test_ownership_and_running_state_are_revalidated_before_cancel(self):
        prompt, scope = self.enrol('smoke')
        write_json(self.home / 'state.json', {'cooling': True})
        running = {'queue_running': [[0, prompt]], 'queue_pending': []}
        pending = {'queue_running': [], 'queue_pending': [[0, prompt]]}
        with patch.object(thermal_monitor, '_owned_listener', side_effect=[True, False]):
            self.client.request.return_value = running
            thermal_monitor.reconcile(self.api, self.client, 8188)
        with patch.object(thermal_monitor, '_owned_listener', return_value=True):
            self.client.request.side_effect = [running, pending]
            thermal_monitor.reconcile(self.api, self.client, 8188)
        self.assertFalse((scope / 'thermal-stop.json').exists())
        self.assertTrue(all(call.args == ('/queue',) for call in self.client.request.call_args_list))

    def test_refused_sleep_keeps_a_live_legacy_registration_until_actual_resume(self):
        prompt, scope = self.enrol()
        path = self.home / 'prompts' / f'{prompt}.json'
        entry = read_json(path)
        entry['epoch'] = {'boot_id': entry.pop('boot_id'), 'cycle_token': None}
        write_json(path, entry)
        running = {'queue_running': [[0, prompt]], 'queue_pending': []}
        self.client.request.side_effect = lambda route, *_: running if route == '/queue' else {'cancelled': True}
        write_json(self.home / 'state.json', {'cooling': True})
        manager = Mock()
        manager.status.return_value = {'owned_process_running': True, 'owned_listener': True, 'queue_known': True}

        def observe_preparing(*_):
            self.assertEqual(gate.status(self.api)['phase'], 'preparing')
            thermal_monitor.reconcile(self.api, self.client, 8188)
            self.assertTrue(path.is_file())
            self.assertFalse((scope / 'thermal-stop.json').exists())
            return [prompt]

        manager.queue_ids.side_effect = observe_preparing
        with patch.object(thermal_monitor, '_owned_listener', return_value=True), \
             patch.object(cycle, '_event'), self.assertRaises(gate.SleepPending):
            cycle.pre(self.api, manager)
        self.assertEqual(gate.status(self.api)['phase'], 'aborted')
        manager.execute.assert_not_called()
        with patch.object(thermal_monitor, '_owned_listener', return_value=True):
            thermal_monitor.reconcile(self.api, self.client, 8188)
            self.assertEqual(read_json(scope / 'thermal-stop.json')['prompt_id'], prompt)
            with patch.object(gate, 'resume_offset', return_value=3):
                thermal_monitor.reconcile(self.api, self.client, 8188)
        self.assertFalse(path.exists())

    def test_unresponsive_history_cannot_starve_running_prompts_or_later_histories(self):
        stale, _ = self.enrol()
        finished, _ = self.enrol()
        live, scope = self.enrol()
        write_json(self.home / 'state.json', {'cooling': True})
        routes = []

        def reply(route, *_):
            routes.append(route)
            if route == '/queue':
                return {'queue_running': [[0, live]], 'queue_pending': []}
            if route == '/history/' + stale:
                raise TimeoutError('offline history')
            return {finished: {'status': {'completed': True}}}

        self.client.request.side_effect = reply
        sweep = thermal_monitor.Sweep()
        with patch.object(thermal_monitor, '_owned_listener', return_value=True), \
             self.assertLogs(thermal_monitor.LOG, level='WARNING') as logs:
            for _ in range(4):
                thermal_monitor.reconcile(self.api, self.client, 8188, sweep)
        cancel = '/api/jobs/' + live + '/cancel'
        self.assertEqual(routes.count(cancel), 1)
        self.assertLess(routes.index(cancel), min(i for i, path in enumerate(routes) if path.startswith('/history/')))
        self.assertTrue((scope / 'thermal-stop.json').is_file())
        self.assertFalse((self.home / 'prompts' / f'{finished}.json').exists())
        self.assertTrue((self.home / 'prompts' / f'{stale}.json').exists())
        self.assertEqual(len(logs.output), 1)

    def test_restore_smoke_requires_both_cycle_and_management_identity(self):
        op = self.api.data / 'comfyui-service/admission.json'
        cycle_file = gate.home(self.api) / 'state.json'
        write_json(cycle_file, {'boot_id': 'boot', 'phase': 'restoring', 'cycle_token': 'cycle'})
        write_json(op, {'operation_id': 'probe'})
        with gate.internal(self.api, 'cycle'):
            prompt, scope = self.enrol('smoke')
        write_json(self.home / 'state.json', {'cooling': True})
        queue = {'queue_running': [[0, prompt]], 'queue_pending': []}
        self.client.request.side_effect = lambda route, *_: queue if route == '/queue' else {}
        with patch.object(thermal_monitor, '_owned_listener', return_value=True), \
             patch.object(thermal_monitor.admission, 'owner_state', return_value=True):
            for token, operation in (('other', 'probe'), ('cycle', 'other'), ('cycle', None), ('cycle', 'probe')):
                write_json(cycle_file, {'boot_id': 'boot', 'phase': 'restoring', 'cycle_token': token})
                write_json(op, {'operation_id': operation})
                thermal_monitor.reconcile(self.api, self.client, 8188)
                self.assertEqual((scope / 'thermal-stop.json').exists(), token == 'cycle' and operation == 'probe')

    def test_cancellation_receipt_uses_the_current_overheat_trigger(self):
        prompt, scope = self.enrol()
        state = self.home / 'state.json'
        write_json(state, {'cooling': True, 'trigger': {'hotspot_c': 101}})
        trigger = {'hotspot_c': 104, 'fan_pwm_percent': 85, 'seconds': 11}

        def respond(path, *_):
            if path == '/queue':
                write_json(state, {'cooling': True, 'trigger': trigger})
                return {'queue_running': [[0, prompt]], 'queue_pending': []}
            return {'cancelled': True}

        self.client.request.side_effect = respond
        with patch.object(thermal_monitor, '_owned_listener', return_value=True):
            thermal_monitor.reconcile(self.api, self.client, 8188)
        self.assertEqual(read_json(scope / 'thermal-stop.json')['thermal'], trigger)

    def test_recovery_of_a_departed_thermal_observer_uses_registry_without_worker(self):
        self.enrol('omni')
        self.assertFalse((self.api.data / 'bridge-worker').exists())
        with patch.object(thermal_monitor, 'ensure_observer') as ensure:
            thermal_monitor.maintain(self.api)
        ensure.assert_called_once_with(self.api)

    def test_restart_keeps_cooldown_and_disk_sampling_overwrites_one_snapshot(self):
        clock = 0
        stopped = False
        self.home.mkdir(parents=True)
        write_json(self.home / 'state.json', {'cooling': True})
        with self.assertRaises(ThermalPaused):
            thermal_monitor.require_dispatch(self.api.data)
        stop = Mock()
        stop.is_set.side_effect = lambda: stopped
        checks = []

        def wait(delay):
            nonlocal clock
            clock += delay
            checks.append(read_json(self.home / 'state.json')['cooling'])
            if clock == 80:
                stop.set()

        def finish():
            nonlocal stopped
            stopped = True

        stop.wait.side_effect = wait
        stop.set.side_effect = finish
        with patch.object(thermal_monitor, 'Event', return_value=stop), \
             patch.object(thermal_monitor, 'Thread'), patch.object(thermal_monitor.signal, 'signal'), \
             patch.object(thermal_monitor.time, 'monotonic', side_effect=lambda: clock), \
             patch.object(thermal_monitor, '_registration_live', return_value=True), \
             patch.object(thermal_monitor, 'gpu_probe', return_value={'hotspot_c': 96, 'fan_pwm_percent': 79}):
            thermal_monitor.run(self.api)
        self.assertEqual(checks[:3], [True, True, False])
        self.assertEqual(clock, 80)
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), ['observer.json', 'state.json'])
        self.assertLess((self.home / 'state.json').stat().st_size, 1024)
        thermal_monitor.require_dispatch(self.api.data)
