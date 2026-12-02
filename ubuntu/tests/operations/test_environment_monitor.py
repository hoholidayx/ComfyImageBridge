"""Environment checks using in-memory GPU samples and a fake service launcher."""
from contextlib import nullcontext
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from comfy_workflow_api.backend import ExternalGpuBusy
from comfy_workflow_api.gateway.native.jobs import Jobs
from comfy_workflow_api.operations import environment_monitor as environment
from comfy_workflow_api.operations.comfyui import admission, auto_start, readiness
from comfy_workflow_api.operations.comfyui.manager import ComfyUIManager
from comfy_workflow_api.operations.power import gate
from comfy_workflow_api.storage import read_json, try_file_lock, write_json
from comfy_workflow_api.workflows.image_jobs.store import ImageJobStore


PCI = '0000:03:00.0'
WORKER = {'pid': 15, 'start_ticks': '28', 'uid': 501, 'boot_id': 'boot'}


def stopped():
    return {'service_instance_id': None, 'recorded_phase': None, 'processes_exited': False,
            'owned_process_running': False, 'listeners': [], 'owned_listener': False,
            'http_healthy': False, 'ready': False, 'queue_known': False, 'queue': {}}


def gpu(utilization, clients=(), *, confirmed=True):
    return {'target': {'pci': PCI, 'utilization_percent': utilization, 'kfd_present': True,
                       'busy_confirmed': bool(utilization) and confirmed}, 'clients': list(clients)}


class EnvironmentMonitorTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api = SimpleNamespace(
            root=self.root, data=self.root / 'data', client=SimpleNamespace(base_url='http://127.0.0.1:8188'),
            settings={'environment_monitor': {'auto_start': True, 'gpu_pci': PCI},
                      'base_url': 'http://127.0.0.1:8188', 'data_dir': str(self.root / 'data')})
        self.worker_state = self.api.data / 'bridge-worker/state.json'
        write_json(self.worker_state, {'phase': 'running', 'process': WORKER})
        self.enterContext(patch.object(gate, 'boot_id', return_value='boot'))
        self.offset = self.enterContext(patch.object(gate, 'resume_offset', return_value=0))
        self.enterContext(patch.object(environment, 'matches', return_value=True))
        self.pending_since = 100.0
        self.api.settings['omni'] = {'enabled': True}
        self.images = self.api.data / 'image-jobs'
        self.images.mkdir(parents=True)
        self.store = ImageJobStore(self.images)
        self.store.accept('image', 'fingerprint', '{}', (), 4)
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET created=100 WHERE task_id='image'")
        self.monitor = environment.EnvironmentMonitor(self.api, WORKER, lambda: self.pending_since)
        self.enterContext(patch.object(environment, 'memory', return_value={'available_bytes': 524288}))
        self.view = environment.EnvironmentView(self.api.data)

    def test_cold_samples_report_activity_and_start_only_with_idle_evidence(self):
        with patch.object(readiness, 'observe', return_value=stopped()), \
             patch.object(environment, 'gpu_probe', side_effect=[gpu(70), gpu(3, confirmed=False), gpu(None), gpu(0)]), \
             patch.object(auto_start, 'request_start') as launch:
            self.monitor.sample()
            with self.assertRaises(ExternalGpuBusy):
                self.view.require_gpu_available()
            launch.assert_not_called()
            self.monitor.sample()
            self.assertEqual(environment.environment_status(self.api.data)['startup_blocker'], 'gpu_unknown')
            self.view.require_gpu_available()
            launch.assert_not_called()
            self.monitor.sample()
            self.assertEqual(environment.environment_status(self.api.data)['startup_blocker'], 'gpu_unknown')
            self.view.require_gpu_available()
            launch.assert_not_called()
            self.monitor.sample()
            launch.assert_called_once_with(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0, self.pending_since)

    def test_operator_stop_requires_a_new_task_and_resets_older_failed_attempt(self):
        manager = ComfyUIManager(self.root, settings=self.api.settings)
        with patch.object(manager, '_stop', return_value=stopped()), \
             patch.object(environment.time, 'time', return_value=120):
            environment.ComfyMonitor(manager, operator=True).execute('stop')
        self.assertEqual(read_json(auto_start.manual_stop_path(self.api.data))['created'], 120)
        write_json(auto_start.attempt_path(self.api.data), {
            'epoch': gate.admission_epoch(self.api), 'phase': 'failed',
            'started_at': '2000-01-01T00:00:00+00:00',
        })
        with patch.object(readiness, 'observe', return_value=stopped()), \
             patch.object(environment, 'gpu_probe', return_value=gpu(0)), \
             patch.object(auto_start, 'request_start') as launch:
            self.monitor.sample()
            self.assertEqual(environment.environment_status(self.api.data)['startup_blocker'], 'waiting_for_new_task')
            launch.assert_not_called()
            self.pending_since = 121
            self.monitor.sample()
            launch.assert_called_once_with(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0, 121)

    def test_requested_launch_cannot_cross_a_later_operator_stop(self):
        write_json(auto_start.manual_stop_path(self.api.data), {
            'boot_id': 'boot', 'service_instance_id': None, 'created': 120, 'observed_at': 'operator-stop',
        })
        manager = ComfyUIManager(self.root, settings=self.api.settings)
        with patch.object(auto_start, 'ComfyUIManager', return_value=manager), \
             patch.object(auto_start, 'matches', return_value=True), \
             patch.object(manager, 'status', return_value=stopped()), \
             patch.object(manager, '_start') as launch, \
             patch.object(auto_start.guard, 'hold', return_value=nullcontext()):
            auto_start.start(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0, 119)
        launch.assert_not_called()

    def test_runtime_activity_requires_proven_external_process(self):
        own = {'pid': 21, 'start_ticks': '30', 'uid': 501}
        other = {'pid': 22, 'start_ticks': '31', 'uid': 501}

        def reading(own_ns, other_ns):
            return gpu(100, [{'client': 'drm:1', 'owner': own, 'engines': {'gfx': own_ns}},
                             {'client': 'drm:2', 'owner': other, 'engines': {'gfx': other_ns}}])

        current = stopped() | {'service_instance_id': 'instance', 'recorded_phase': 'running',
            'owned_process_running': True, 'listeners': ['owned'], 'owned_listener': True,
            'http_healthy': True, 'ready': True, 'queue_known': True,
            'queue': {'queue_running': [[0, 'prompt']], 'queue_pending': []}}
        write_json(self.api.data / 'comfyui-service/state.json', {'service_instance_id': 'instance', 'phase': 'running'})
        with patch.object(readiness, 'observe', return_value=current), \
             patch.object(readiness, 'known_members', return_value={21: own}), \
             patch.object(readiness, 'process_identity', side_effect={21: own, 22: other}.get), \
             patch.object(readiness, 'owned_owner', side_effect=lambda owner, *_: owner == own), \
             patch.object(environment, 'gpu_probe', side_effect=[reading(5, 0), reading(15, 0), reading(25, 4)]), \
             patch.object(auto_start, 'request_start') as launch:
            self.monitor.sample()
            self.monitor.sample()
            self.view.require_gpu_available()
            self.monitor.sample()
        with self.assertRaises(ExternalGpuBusy):
            self.view.require_gpu_available()
        self.assertIsNone(self.view.external_error(prompt_id='retired-prompt'))
        self.assertEqual(self.view.external_error(prompt_id='prompt')['code'], ExternalGpuBusy.code)
        status = environment.environment_status(self.api.data)
        self.assertEqual(status['external_gpu']['pids'], [22])
        self.assertEqual(status['mem_available_bytes'], 524288)
        self.assertFalse((self.api.data / 'hardware-monitor').exists())
        launch.assert_not_called()

    def test_monitor_reaps_only_a_proven_stale_management_gate(self):
        path = self.api.data / 'comfyui-service/admission.json'
        record = {'blocked': True, 'operation_id': 'owned', 'owner': {'pid': 123}}
        write_json(path, record)
        with patch.object(readiness, 'observe', return_value=stopped()), \
             patch.object(environment, 'gpu_probe', return_value=gpu(0)), \
             patch.object(auto_start, 'request_start') as launch:
            for alive, reason in ((True, 'service_management'), (None, 'management_owner_unknown')):
                with patch.object(admission, 'owner_state', return_value=alive):
                    self.monitor.sample()
                self.assertEqual(environment.environment_status(self.api.data)['startup_blocker'], reason)
                self.assertEqual(read_json(path), record)
            launch.assert_not_called()
            with patch.object(admission, 'owner_state', return_value=False):
                self.monitor.sample()
        self.assertFalse(path.exists())
        launch.assert_called_once()

    def test_last_request_withdrawn_during_gpu_probe_preserves_launch_opportunity(self):
        manager = ComfyUIManager(self.root, settings=self.api.settings)
        jobs = Jobs(self.api.data, [], 4)
        with jobs.store.transaction(immediate=True) as db:
            jobs.store.insert(db, 'video', 'owner', 'key', 'fp', 'video', 'v1', {}, 1, {})
        def probe(*args, **kwargs):
            jobs.cancel('owner', 'video')
            if expire_image:
                self.store.finish('image', 'failed', 'backend_unavailable', None, None, 4)
            return {'status': 'idle'}

        def launch(before_launch):
            before_launch()
            spawned.append(True)
            return {}

        spawned = []
        expire_image = True
        with patch.object(auto_start, 'ComfyUIManager', return_value=manager), \
             patch.object(auto_start, 'matches', return_value=True), \
             patch.object(manager, 'status', return_value=stopped()), \
             patch.object(manager, '_start', side_effect=launch), \
             patch.object(manager, '_smoke', return_value={'ready': True}) as smoke, \
             patch.object(auto_start.guard, 'hold', return_value=nullcontext()), \
             patch.object(auto_start, 'gpu_probe', side_effect=probe):
            epoch = gate.admission_epoch(self.api)
            auto_start.start(self.api, PCI, WORKER, epoch, 0, self.pending_since)
            self.assertEqual(read_json(auto_start.attempt_path(self.api.data))['phase'], 'deferred')
            self.assertEqual(spawned, [])
            smoke.assert_not_called()
            expire_image = False
            self.store.accept('another-image', 'other', '{}', (), 4)
            auto_start.start(self.api, PCI, WORKER, epoch, 0, self.pending_since)
            self.assertEqual(spawned, [True])
            smoke.assert_called_once()

    def test_pending_row_expiring_during_idle_window_does_not_start_service(self):
        self.api.settings['wait_timeout'] = 60
        manager = ComfyUIManager(self.root, settings=self.api.settings)
        with self.store.transaction() as db:
            db.execute('UPDATE jobs SET created=?', (time.time(),))

        def expire_during_probe(*args, **kwargs):
            with self.store.transaction() as db:
                db.execute('UPDATE jobs SET created=?', (time.time() - 61,))
            return {'status': 'idle'}

        with patch.object(auto_start, 'ComfyUIManager', return_value=manager), \
             patch.object(auto_start, 'matches', return_value=True), patch.object(manager, 'status', return_value=stopped()), \
             patch.object(manager, '_start', side_effect=lambda before_launch: before_launch()), \
             patch.object(manager, '_smoke') as smoke, patch.object(auto_start.guard, 'hold', return_value=nullcontext()), \
             patch.object(auto_start, 'gpu_probe', side_effect=expire_during_probe):
            auto_start.start(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0)
        smoke.assert_not_called()
        attempt = read_json(auto_start.attempt_path(self.api.data))
        self.assertEqual(attempt['phase'], 'deferred')
        self.assertIn('timeout', attempt['reason'])

    def test_snapshot_is_invalid_after_resume_or_worker_exit(self):
        with patch.object(readiness, 'observe', return_value=stopped()), \
             patch.object(environment, 'gpu_probe', return_value=gpu(30)):
            self.monitor.sample()
        self.assertIsNotNone(self.view.external_error())
        self.offset.return_value = 1
        self.assertIsNone(self.view.external_error())
        self.offset.return_value = 0
        snapshot = environment._snapshot_path(self.api.data)
        value = read_json(snapshot)
        write_json(snapshot, value | {'sampled_at': time.monotonic() - 60})
        self.assertIsNone(self.view.external_error())
        write_json(snapshot, value)
        write_json(self.worker_state, {'phase': 'stopping', 'process': WORKER})
        self.assertIsNone(self.view.external_error())
        self.assertTrue(environment.environment_status(self.api.data)['stale'])

    def test_external_evidence_is_invalid_after_instance_or_sleep_cycle_changes(self):
        with patch.object(readiness, 'observe', return_value=stopped()), \
             patch.object(environment, 'gpu_probe', return_value=gpu(30)):
            self.monitor.sample()
        self.assertIsNotNone(self.view.external_error())
        state = self.api.data / 'comfyui-service/state.json'
        for replacement in ({'phase': 'stopping'}, {'service_instance_id': 'replacement'}):
            write_json(state, replacement)
            self.assertIsNone(self.view.external_error())
        state.unlink()
        self.assertIsNotNone(self.view.external_error())
        write_json(gate.home(self.api) / 'state.json',
                   {'cycle_token': 'another-cycle', 'boot_id': 'boot', 'phase': 'complete'})
        self.assertIsNone(self.view.external_error())

    def test_manager_start_uses_gate_and_persists_failed_attempt_across_worker_restart(self):
        manager = ComfyUIManager(self.root, settings=self.api.settings)

        def fake_launch(before_launch):
            self.assertTrue((manager.data / 'admission.json').is_file())
            before_launch()
            return {}

        with patch.object(auto_start, 'ComfyUIManager', return_value=manager), \
             patch.object(auto_start, 'matches', return_value=True), \
             patch.object(manager, 'status', side_effect=[stopped(), stopped()]), \
             patch.object(manager, '_start', side_effect=fake_launch) as launch, \
             patch.object(manager, '_smoke', return_value={'ready': False}) as smoke, \
             patch.object(auto_start.guard, 'hold', return_value=nullcontext()), \
             patch.object(auto_start, 'gpu_probe', return_value={'status': 'idle'}):
            epoch = gate.admission_epoch(self.api)
            auto_start.start(self.api, PCI, WORKER, epoch, 0)
            replacement = WORKER | {'pid': 18, 'start_ticks': '37'}
            write_json(self.worker_state, {'phase': 'running', 'process': replacement})
            auto_start.start(self.api, PCI, replacement, epoch, 0)
        launch.assert_called_once()
        smoke.assert_called_once_with(cold=True)
        self.assertEqual(read_json(auto_start.attempt_path(self.api.data))['phase'], 'failed')
        self.assertFalse((manager.data / 'admission.json').exists())

    def test_port_conflict_and_sleep_gate_prevent_start(self):
        manager = ComfyUIManager(self.root, settings=self.api.settings)
        with patch.object(auto_start, 'ComfyUIManager', return_value=manager), \
             patch.object(auto_start, 'matches', return_value=True), \
             patch.object(manager, 'status', return_value=stopped() | {'listeners': ['foreign']}), \
             patch.object(manager, '_start') as launch, \
             patch.object(auto_start.guard, 'hold', return_value=nullcontext()), \
             patch.object(auto_start, 'gpu_probe') as probe:
            auto_start.start(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0)
            write_json(gate.home(self.api) / 'state.json',
                       {'cycle_token': 'cycle', 'boot_id': 'boot', 'phase': 'preparing'})
            auto_start.start(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0)
        launch.assert_not_called()
        probe.assert_not_called()
        self.assertFalse(auto_start.attempt_path(self.api.data).exists())

    def test_external_activity_during_final_idle_window_reaches_frontends(self):
        with patch.object(readiness, 'observe', return_value=stopped()), \
             patch.object(environment, 'gpu_probe', return_value=gpu(0)), \
             patch.object(auto_start, 'request_start'):
            self.monitor.sample()
        manager = ComfyUIManager(self.root, settings=self.api.settings)
        with patch.object(auto_start, 'ComfyUIManager', return_value=manager), \
             patch.object(auto_start, 'matches', return_value=True), \
             patch.object(manager, 'status', return_value=stopped()), \
             patch.object(manager, '_start', side_effect=lambda before_launch: before_launch()), \
             patch.object(manager, '_smoke') as smoke, \
             patch.object(auto_start.guard, 'hold', return_value=nullcontext()), \
             patch.object(auto_start, 'gpu_probe', return_value={'status': 'busy'}), \
             self.assertNoLogs(auto_start.LOG, level='WARNING'):
            auto_start.start(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0)
        smoke.assert_not_called()
        self.assertEqual(read_json(auto_start.attempt_path(self.api.data))['phase'], 'deferred')
        with self.assertRaises(ExternalGpuBusy):
            self.view.require_gpu_available()

    def test_active_startup_lock_prevents_a_second_launcher(self):
        with try_file_lock(self.worker_state.parent / 'auto-start.lock'), \
             patch.object(auto_start.subprocess, 'Popen') as launch:
            auto_start.request_start(self.api, PCI, WORKER, gate.admission_epoch(self.api), 0)
        launch.assert_not_called()
