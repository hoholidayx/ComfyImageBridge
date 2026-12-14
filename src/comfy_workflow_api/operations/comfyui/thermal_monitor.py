"""Demand-lived thermal protection shared by generation and render verification."""
import argparse
from contextlib import nullcontext
import logging
import math
import os
import signal
import subprocess
import sys
from threading import Event, Thread
import time
from urllib.parse import urlsplit

from ...backend import BackendContext, BackendUnavailable, ThermalPaused
from ...client import APIError, Client
from ...settings import bridge_base_url, environment_gpu_pci
from ...storage import is_job_id, now, read_json, try_file_lock, write_json
from ..bridge.control import NOHUP, reap_on_exit
from ..hardware.probe import gpu_probe
from ..hardware.thermal_guard import SAMPLE_SECONDS, ThermalWindow
from ..power import gate
from ..process_identity import identity, matches
from . import admission, readiness


LOG = logging.getLogger(__name__)
_SCOPES = {'image': 'runs', 'omni': 'omni-runs', 'smoke': 'comfyui-service/health'}
_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


def _home(data):
    return data / 'comfyui-service/thermal'


def _read_record(path):
    try:
        value = read_json(path)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def status(data):
    state = _read_record(_home(data) / 'state.json')
    sampled_at = state.get('sampled_at')
    offset = state.get('resume_offset')
    age = time.monotonic() - sampled_at if isinstance(sampled_at, (int, float)) else -1
    stale = (state.get('boot_id') != gate.boot_id() or not 0 <= age <= 3
             or not isinstance(offset, (int, float)) or abs(offset - gate.resume_offset()) > 0.05)
    return {'cooling': state.get('cooling') is True, 'observed_at': state.get('observed_at'),
            'hotspot_c': None if stale else state.get('hotspot_c'),
            'fan_pwm_percent': None if stale else state.get('fan_pwm_percent'),
            'pci': state.get('pci'), 'stale': stale}


def require_dispatch(data):
    if _read_record(_home(data) / 'state.json').get('cooling') is True:
        raise ThermalPaused()


def _registration_live(data):
    return next((_home(data) / 'prompts').glob('*.json'), None) is not None


def _observer_running(home):
    state = _read_record(home / 'observer.json')
    return state.get('running') is True and matches(state.get('process'))


def ensure_observer(api):
    home = _home(api.data)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = time.monotonic() + 5
    launched = None
    while not _observer_running(home):
        if launched is None:
            with try_file_lock(home / 'observer.lock') as slot:
                if slot is not None:
                    command = [NOHUP, sys.executable, '-m', 'comfy_workflow_api.operations.comfyui.thermal_monitor',
                               '--root', str(api.root), '--lock-fd', str(slot.fileno())]
                    try:
                        with (home / 'observer.log').open('ab', buffering=0) as log:
                            launched = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                                        stderr=subprocess.STDOUT, start_new_session=True,
                                                        pass_fds=(slot.fileno(),))
                    except OSError as exc:
                        raise BackendUnavailable('Could not start the Bridge thermal monitor') from exc
                    reap_on_exit(launched)
        if time.monotonic() >= deadline or (launched is not None and launched.poll() is not None):
            raise BackendUnavailable('The Bridge thermal monitor did not establish ownership')
        time.sleep(0.05)


def maintain(api):
    """Restore a departed watcher if protected work or a cooldown still exists."""
    if gate.boot_id() and (_registration_live(api.data)
                           or _read_record(_home(api.data) / 'state.json').get('cooling') is True):
        ensure_observer(api)


def register(api, kind, task_id, prompt_id, service_instance_id):
    boot = gate.boot_id()
    if not service_instance_id or not boot or not readiness.managed_url(api):
        return  # An unmanaged SDK target is outside local process ownership.
    if kind not in _SCOPES or not is_job_id(task_id) or not is_job_id(prompt_id):
        raise ValueError('Invalid thermal prompt registration')
    path = _home(api.data) / 'prompts' / f'{prompt_id}.json'
    with gate.admission_lock(api):
        gate.assert_allowed(api)
        current = admission.service_state(api)
        if readiness.instance_id(current) != service_instance_id:
            raise BackendUnavailable('ComfyUI instance changed before prompt registration')
        if not readiness.known_members(current):
            return
        require_dispatch(api.data)
        cycle = gate.status(api)
        management = _read_record(api.data / 'comfyui-service/admission.json') if kind == 'smoke' else {}
        write_json(path, {'kind': kind, 'task_id': task_id, 'prompt_id': prompt_id,
                          'service_instance_id': service_instance_id, 'boot_id': boot,
                          'resume_offset': gate.resume_offset(), 'registered_at': time.monotonic(),
                          'operation_id': management.get('operation_id'),
                          'restore_token': cycle.get('cycle_token') if cycle['active'] else None})
    try:
        ensure_observer(api)
        require_dispatch(api.data)
    except BackendUnavailable:
        path.unlink(missing_ok=True)  # The caller has not attempted the POST.
        raise


def _present_ids(queue, key):
    rows = queue[key]
    if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) < 2 for row in rows):
        raise ValueError('Malformed ComfyUI queue')
    return {row[1] for row in rows if is_job_id(row[1])}


def _scope(data, entry):
    return data / _SCOPES[entry['kind']] / entry['task_id']


def _same_execution(entry):
    # 0.14.0 stored boot_id inside the admission epoch, alongside the sleep attempt token.
    recorded = entry.get('boot_id') or entry.get('epoch', {}).get('boot_id')
    boot = gate.boot_id()
    if not boot or not recorded:
        return None
    if recorded != boot:
        return False
    offset = entry.get('resume_offset')
    if type(offset) not in (int, float) or not math.isfinite(offset):
        return None
    return abs(offset - gate.resume_offset()) <= 0.05


def _owned_listener(api, port, instance):
    current = admission.service_state(api)
    return (readiness.instance_id(current) == instance and current.get('phase') != 'stopping'
            and readiness.owns_listeners(readiness.listeners(port), current, readiness.known_members(current)))


def _cancel(api, client, port, entry):
    """Fence the targeted request behind the same gate as submission and management."""
    prompt = entry['prompt_id']
    receipt = _scope(api.data, entry) / 'thermal-stop.json'
    with gate.admission_lock(api):
        cycle = gate.status(api)
        management = admission.blocking_operation(api.data / 'comfyui-service') or {}
        if cycle['active'] and (entry['kind'] != 'smoke' or cycle.get('phase') != 'restoring'
                               or not entry.get('restore_token') or cycle.get('cycle_token') != entry['restore_token']
                               or not entry.get('operation_id') or entry['operation_id'] != management.get('operation_id')):
            return
        if management and (management['owner_state'] != 'live' or entry['kind'] != 'smoke'
                           or not entry.get('operation_id') or management.get('operation_id') != entry['operation_id']):
            return
        latest = _read_record(_home(api.data) / 'state.json')
        if (receipt.exists() or _same_execution(entry) is not True
                or not latest.get('cooling')
                or not _owned_listener(api, port, entry['service_instance_id'])
                or prompt not in _present_ids(client.request('/queue'), 'queue_running')):
            return
        value = {'prompt_id': prompt, 'service_instance_id': entry['service_instance_id'],
                 'requested_at': now(), 'thermal': latest.get('trigger'), 'state': 'attempted'}
        write_json(receipt, value, create_parent=False)
        try:
            response = client.request('/api/jobs/' + prompt + '/cancel', 'POST', {})
            if isinstance(response, dict) and response.get('cancelled') is False:
                value['state'] = 'rejected'
        except APIError as exc:
            value['http_status'] = exc.status
            if 400 <= exc.status < 500:
                value['state'] = 'rejected'
            else:
                LOG.warning('Thermal cancellation response for %s is uncertain: HTTP %s', prompt, exc.status)
        except (OSError, RuntimeError) as exc:
            value['response_error'] = type(exc).__name__
            LOG.warning('Thermal cancellation response for %s is uncertain: %s', prompt, type(exc).__name__)
        write_json(receipt, value, create_parent=False)


def _still_submitting(api, entry):
    if entry['kind'] == 'smoke':
        operation = _read_record(api.data / 'comfyui-service/admission.json')
        return bool(entry['operation_id'] and operation.get('operation_id') == entry['operation_id']
                    and matches(operation.get('owner')))
    inflight = api.data / 'comfyui-service/inflight'
    return any(record.get('task_id') == entry['task_id'] and matches(record.get('owner'))
               for record in map(_read_record, inflight.glob('*.json')))


class Sweep:
    def __init__(self):
        self.history_after = ''
        self.warned = {}

    def warning(self, operation, prompt, error):
        at = time.monotonic()
        if operation not in self.warned or at - self.warned[operation] >= 60:
            LOG.warning('Thermal %s for %s: %s', operation, prompt, error)
            self.warned[operation] = at


def reconcile(api, client, port, sweep=None):
    sweep = sweep or Sweep()
    cycle = gate.status(api)
    if cycle['active'] and cycle.get('phase') != 'restoring':
        return
    latest = _read_record(_home(api.data) / 'state.json')
    current = readiness.instance_id(admission.service_state(api))
    entries = []
    for path in (_home(api.data) / 'prompts').glob('*.json'):
        entry = _read_record(path)
        try:
            if (entry['kind'] not in _SCOPES or not is_job_id(entry['task_id'])
                    or not is_job_id(entry['prompt_id']) or path.stem != entry['prompt_id']):
                continue
            bound = _same_execution(entry)
            if (bound is False or (entry['service_instance_id'] != current
                                   and admission.retired(api, entry['service_instance_id']))):
                path.unlink(missing_ok=True)
            elif bound and entry['service_instance_id'] == current:
                entries.append((path, entry))
        except _READ_ERRORS as exc:
            sweep.warning('registration', path.stem, exc)
    if not entries:
        return
    if not current or not _owned_listener(api, port, current):
        return
    queue = client.request('/queue')
    running = _present_ids(queue, 'queue_running')
    pending = _present_ids(queue, 'queue_pending')
    history = []
    for path, entry in entries:
        prompt = entry['prompt_id']
        if prompt in running and latest.get('cooling'):
            try:
                _cancel(api, client, port, entry)
            except (*_READ_ERRORS, RuntimeError) as exc:
                sweep.warning('cancellation', prompt, exc)
        elif prompt not in running and prompt not in pending:
            history.append((path, entry))
    if not history:
        return
    # One bounded history lookup per sweep. Rotate past a timed-out entry as well.
    path, entry = min(history, key=lambda row: (row[0].stem <= sweep.history_after, row[0].stem))
    prompt = sweep.history_after = entry['prompt_id']
    try:
        if _still_submitting(api, entry):
            return
        result = client.request('/history/' + prompt).get(prompt, {}).get('status', {})
        terminal = (result.get('completed') or result.get('status_str') == 'error'
                    or any(isinstance(row, list) and row and row[0] == 'execution_interrupted'
                           for row in result.get('messages', [])))
        if terminal or time.monotonic() - entry['registered_at'] >= api.settings['wait_timeout']:
            path.unlink(missing_ok=True)
    except (*_READ_ERRORS, RuntimeError) as exc:
        sweep.warning('history', prompt, exc)


def run(api):
    home = _home(api.data)
    observer = {'process': identity(os.getpid()), 'log': str(home / 'observer.log'), 'sighup': 'ignored'}
    closing = Event()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: closing.set())
    client = Client(bridge_base_url(api.settings), timeout=1)
    port = urlsplit(client.base_url).port or 80
    picker = environment_gpu_pci(api.settings)
    boot = gate.boot_id()
    offset = gate.resume_offset()
    initial = _read_record(home / 'state.json')
    window = ThermalWindow(cooling=initial.get('cooling') is True)
    trigger = initial.get('trigger') if window.cooling else None
    idle_since = None

    def supervise():
        sweep = Sweep()
        while not closing.is_set():
            try:
                reconcile(api, client, port, sweep)
            except (*_READ_ERRORS, RuntimeError) as exc:
                sweep.warning('queue inspection', 'observer', exc)
            closing.wait(SAMPLE_SECONDS)

    thread = Thread(target=supervise, name='bridge-thermal-cancel')
    write_json(home / 'observer.json', {**observer, 'running': True})
    thread.start()
    try:
        while not closing.is_set():
            at = time.monotonic()
            if not _registration_live(api.data) and not window.cooling:
                idle_since = at if idle_since is None else idle_since
                if at - idle_since >= 10:
                    with gate.admission_lock(api):
                        if not _registration_live(api.data):
                            write_json(home / 'observer.json', {**observer, 'running': False})
                            break
            else:
                idle_since = None
            new_offset = gate.resume_offset()
            if abs(new_offset - offset) > 0.05:
                window = ThermalWindow(cooling=window.cooling)
                offset = new_offset
            reading = gpu_probe(api.root, timeout_seconds=0.75, allow_during_restore=True, mode='thermal', pci=picker)
            if abs(gate.resume_offset() - offset) > 0.05:
                reading = {}
            hotspot, fan = reading.get('hotspot_c'), reading.get('fan_pwm_percent')
            before = window.cooling
            hot_since = window.hot_since
            cooling = window.observe(at, hotspot, fan)
            if cooling and not before:
                trigger = {'hotspot_c': hotspot, 'fan_pwm_percent': fan, 'seconds': at - hot_since, 'observed_at': now()}
            elif not cooling:
                trigger = None
            with gate.admission_lock(api) if cooling != before else nullcontext():
                write_json(home / 'state.json', {'cooling': cooling, 'boot_id': boot, 'resume_offset': offset,
                           'sampled_at': at, 'observed_at': now(), 'pci': reading.get('pci') or picker,
                           'hotspot_c': hotspot, 'fan_pwm_percent': fan, 'trigger': trigger})
            closing.wait(max(0, SAMPLE_SECONDS - (time.monotonic() - at)))
    finally:
        closing.set()
        thread.join()
        write_json(home / 'observer.json', {**observer, 'running': False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--lock-fd', required=True, type=int)
    args = parser.parse_args()
    os.umask(0o077)
    with os.fdopen(args.lock_fd, 'ab'):
        run(BackendContext(args.root))


if __name__ == '__main__':
    main()
