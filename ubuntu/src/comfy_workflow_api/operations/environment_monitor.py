"""Observe the environment once per shared worker and expose fresh evidence."""
from contextlib import contextmanager
import logging
import sqlite3
from threading import Event, Thread
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from ..backend import ExternalGpuBusy, ThermalPaused
from ..client import Client
from ..settings import environment_gpu_pci
from ..storage import now, read_json, write_json
from ..task_status.queues import comfy_order
from .comfyui import admission, auto_start, readiness, task_observer, thermal_monitor
from .hardware.gpu_activity import active_clients
from .hardware.probe import gpu_probe, memory
from .power import gate, guard
from .process_identity import matches


LOG = logging.getLogger(__name__)
ACTIVE_SECONDS = 5
IDLE_SECONDS = 15


def _snapshot_path(data):
    return data / 'bridge-worker/environment.json'


def fresh_environment(data):
    try:
        state = read_json(_snapshot_path(data))
        age = time.monotonic() - state['sampled_at']
        if (state['interval_seconds'] not in (ACTIVE_SECONDS, IDLE_SECONDS)
                or not isinstance(state.get('external_gpu'), dict)
                or not 0 <= age <= 2 * state['interval_seconds'] or not matches(state['worker'])
                or abs(state['resume_offset'] - gate.resume_offset()) > 0.05):
            return None
        worker_state = read_json(data / 'bridge-worker/state.json')
        if worker_state.get('phase') != 'running' or worker_state.get('process') != state['worker']:
            return None
        context = SimpleNamespace(data=data)
        service = admission.service_state(context)
        if (state['service_instance_id'] != readiness.instance_id(service)
                or state['service_phase'] != service.get('phase')
                or state['epoch'] != gate.admission_epoch(context) or gate.status(context)['active']):
            return None
        return state
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _cold_busy(state, attempt):
    try:
        return (attempt.get('reason') == ExternalGpuBusy.code and attempt['worker'] == state['worker']
                and attempt['epoch'] == state['epoch']
                and attempt['pci'] == (state['gpu'] or {}).get('pci')
                and attempt['sampled_at'] > state['sampled_at']
                and 0 <= time.monotonic() - attempt['sampled_at'] <= ACTIVE_SECONDS
                and abs(attempt['resume_offset'] - state['resume_offset']) <= 0.05)
    except (KeyError, TypeError):
        return False


class EnvironmentView:
    def __init__(self, data):
        self.data = data

    def status_snapshot(self):
        return fresh_environment(self.data)

    def external_error(self, *, prompt_id=None):
        state = fresh_environment(self.data)
        if state is None:
            return None
        activity = state['external_gpu']
        if prompt_id is not None and prompt_id not in state.get('active_prompt_ids', []):
            return None
        if activity.get('state') == 'busy':
            observed = state.get('observed_at')
        elif prompt_id is None:
            attempt = auto_start.read_attempt(self.data)
            observed = attempt['observed_at'] if _cold_busy(state, attempt) else None
        else:
            observed = None
        return {'code': ExternalGpuBusy.code, 'observed_at': observed} if observed is not None else None

    def require_gpu_available(self):
        if self.external_error():
            raise ExternalGpuBusy()

    def require_dispatch(self):
        self.require_gpu_available()
        thermal_monitor.require_dispatch(self.data)


class ComfyMonitor:
    """The lifecycle policy used by demand startup, operators and sleep recovery."""

    queue_ids = staticmethod(readiness.queue_ids)

    def __init__(self, manager, *, operator=False):
        self.manager = manager
        self.data = manager.data_root
        self.operator = operator

    def status(self):
        current = self.manager.status()
        environment = environment_status(self.data)
        if environment['stale']:
            if current.get('ready'):
                environment['comfy_state'] = 'ready'
            elif current.get('owned_process_running'):
                environment['comfy_state'] = 'unready'
            elif ('http_healthy' in current and 'processes_exited' in current
                  and readiness.confirmed_stopped(current)):
                environment['comfy_state'] = 'stopped'
        return {**current, 'environment': environment}

    def execute(self, action):
        if action == 'status':
            return self.status()
        if action == 'stop':
            return self.manager.execute(action, after_stop=self._operator_stop if self.operator else None)
        return self.manager.execute(action, before_action=self._require_render)

    def _require_render(self):
        try:
            thermal_monitor.require_dispatch(self.data)
        except ThermalPaused:
            thermal_monitor.maintain(SimpleNamespace(data=self.data, root=self.manager.root))
            raise

    def _operator_stop(self, current):
        if not current.get('blocked') and not current.get('busy') and readiness.confirmed_stopped(current):
            write_json(auto_start.manual_stop_path(self.data), {
                'service_instance_id': current['service_instance_id'], 'boot_id': gate.boot_id(),
                'created': time.time(), 'observed_at': now(),
            })

    def start_if_stopped(self, *, operation_id, expected_sleep_epoch, prepare, before_launch):
        def check(current):
            thermal_monitor.require_dispatch(self.data)
            prepare(current)

        def launch():
            before_launch()
            thermal_monitor.require_dispatch(self.data)

        return self.manager.start_if_stopped(operation_id=operation_id, expected_sleep_epoch=expected_sleep_epoch,
                                             prepare=check, before_launch=launch)


def environment_status(data):
    state = fresh_environment(data)
    attempt = auto_start.read_attempt(data)
    startup = {key: attempt[key] for key in ('phase', 'reason', 'observed_at', 'process', 'log') if key in attempt}
    if state is None:
        thermal = thermal_monitor.status(data)
        return {'comfy_state': 'unknown', 'stale': True, 'startup': startup, 'thermal': thermal,
                'startup_blocker': 'thermal_cooldown' if thermal['cooling'] else None}
    status = {key: state.get(key) for key in ('observed_at', 'comfy_state', 'startup_blocker', 'service_instance_id',
                                         'queue', 'gpu', 'mem_available_bytes', 'external_gpu')}
    if _cold_busy(state, attempt):
        status.update(startup_blocker=ExternalGpuBusy.code, external_gpu={'state': 'busy', 'pids': []})
    if status['external_gpu'].get('state') == 'busy':
        status['error_code'] = ExternalGpuBusy.code
    thermal = thermal_monitor.status(data)
    if status['startup_blocker'] in (None, 'thermal_cooldown'):
        status['startup_blocker'] = 'thermal_cooldown' if thermal['cooling'] else None
    return {**status, 'stale': False, 'startup': startup, 'thermal': thermal}


class EnvironmentMonitor:
    def __init__(self, api, worker, pending):
        self.api = api
        self.worker = worker
        self.pending = pending
        self.stopping = Event()
        self.client = Client(api.client.base_url, timeout=2)
        self.port = urlsplit(self.client.base_url).port or 80
        self.clients = {}
        self.previous_scope = None
        self.previous_offset = 0
        self.auto_start = api.settings['environment_monitor']['auto_start']
        self.pci = environment_gpu_pci(api.settings)

    @contextmanager
    def running(self):
        thread = Thread(target=self.run, name='bridge-environment')
        thread.start()
        try:
            yield
        finally:
            self.stopping.set()
            thread.join()

    def _activity(self, current, gpu, clients, stopped, stable, scope, offset):
        if scope != self.previous_scope or abs(offset - self.previous_offset) > 0.05 or not stable:
            self.clients = {}
        active, self.clients = active_clients(self.clients, clients)
        self.previous_scope = scope
        self.previous_offset = offset
        if not stable or gpu is None:
            return {'state': 'unknown', 'pids': []}
        live = readiness.known_members(current)
        external = set()
        if live or stopped:
            for owner in active:
                process = readiness.process_identity(owner['pid'])
                if (process and process['start_ticks'] == owner['start_ticks'] and process['uid'] == owner['uid']
                        and not readiness.owned_owner(process, current, live)):
                    external.add(owner['pid'])
        utilization = gpu.get('utilization_percent')
        if external or (stopped and gpu.get('busy_confirmed')):
            return {'state': 'busy', 'pids': sorted(external)}
        return {'state': 'idle' if utilization == 0 else 'unknown', 'pids': []}

    def sample(self):
        started = time.monotonic()
        offset = gate.resume_offset()
        epoch = gate.admission_epoch(self.api)
        before = admission.service_state(self.api)
        folder = self.api.data / 'comfyui-service'
        with gate.admission_lock(self.api):
            managing = admission.blocking_operation(folder)
        current = readiness.observe(folder, self.client, self.port)
        reading = gpu_probe(self.api.root, mode='environment', pci=self.pci)
        gpu = reading.get('target')
        pending_created = self.pending()
        waiting = pending_created is not None
        asleep = gate.status(self.api)['active']
        after = admission.service_state(self.api)
        stable = (readiness.instance_id(before) == current['service_instance_id'] == readiness.instance_id(after)
                  and before.get('phase') == after.get('phase') and epoch == gate.admission_epoch(self.api)
                  and abs(offset - gate.resume_offset()) <= 0.05 and not asleep)
        with gate.admission_lock(self.api):
            managing = admission.blocking_operation(folder) or managing
        stopped = stable and managing is None and readiness.confirmed_stopped(current)
        scope = (epoch, current['service_instance_id'], (gpu or {}).get('pci'))
        activity = self._activity(current, gpu, reading.get('clients', []), stopped, stable, scope, offset)
        queue = current['queue'] if stable and current['queue_known'] and current['owned_listener'] else {}
        running = queue.get('queue_running', [])
        queued = queue.get('queue_pending', [])
        ids = sorted({row[1] for row in running + queued
                      if isinstance(row, (list, tuple)) and len(row) > 1 and isinstance(row[1], str)})
        interval = ACTIVE_SECONDS if waiting or running or queued else IDLE_SECONDS
        started_comfy = current['owned_process_running']
        comfy_state = 'ready' if stable and current['ready'] else (
            'stopped' if stopped else 'unready' if started_comfy else 'unknown')
        attempt = auto_start.read_attempt(self.api.data)
        manual_stop = auto_start.read_manual_stop(self.api.data, current, epoch)
        tried = auto_start.already_attempted(attempt, epoch, current, offset, manual_stop)
        cooling = thermal_monitor.status(self.api.data)['cooling']
        blocker = None
        if asleep:
            blocker = 'sleep_gate'
        elif managing is not None:
            blocker = 'management_owner_unknown' if managing['owner_state'] == 'unknown' else 'service_management'
        elif current['listeners'] and not current['owned_listener']:
            blocker = 'port_conflict'
        elif activity['state'] == 'busy':
            blocker = ExternalGpuBusy.code
        elif cooling:
            blocker = 'thermal_cooldown'
        elif comfy_state == 'unready':
            blocker = 'comfy_unready'
        elif stopped:
            if tried:
                blocker = 'start_failed'
            elif not self.auto_start:
                blocker = 'auto_start_disabled'
            elif waiting and not auto_start.new_after_stop(pending_created, manual_stop):
                blocker = 'waiting_for_new_task'
            elif activity['state'] != 'idle' or not gpu.get('kfd_present'):
                blocker = 'gpu_unknown'
        elif not stable or not current['ready']:
            blocker = 'comfy_state_unknown'
        write_json(_snapshot_path(self.api.data), {
            'worker': self.worker, 'sampled_at': started, 'observed_at': now(), 'resume_offset': offset,
            'base_url': self.client.base_url, 'epoch': epoch, 'service_phase': after.get('phase'),
            'interval_seconds': interval, 'comfy_state': comfy_state, 'service_instance_id': current['service_instance_id'],
            'startup_blocker': blocker, 'gpu': gpu, 'mem_available_bytes': memory()['available_bytes'],
            'queue_order': comfy_order(queue), 'confirmed_at': time.time(),
            'external_gpu': activity, 'active_prompt_ids': ids,
            'queue': {'running': len(running), 'pending': len(queued)} if queue else None,
        })
        if running:
            use = (gpu or {}).get('utilization_percent')
            task_observer.observe(self.api, queue, gpu_sample=(use, [] if use is not None else ['GPU metric unavailable']))
        if not asleep:
            thermal_monitor.maintain(self.api)
            guard.maintain_queue(self.api, epoch)
        if waiting and stopped and blocker is None and not self.stopping.is_set() and self.worker and epoch['boot_id']:
            auto_start.request_start(self.api, gpu['pci'], self.worker, epoch, offset, pending_created)
        return max(0, interval - (time.monotonic() - started))

    def run(self):
        while not self.stopping.is_set():
            try:
                delay = self.sample()
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as exc:
                LOG.warning('Environment observation unavailable: %s', type(exc).__name__)
                delay = ACTIVE_SECONDS
            self.stopping.wait(delay)
