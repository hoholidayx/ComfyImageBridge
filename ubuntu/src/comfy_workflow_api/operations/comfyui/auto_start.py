"""One bounded, detached ComfyUI startup requested by the shared worker."""
import argparse
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

from ...backend import BackendContext, BackendUnavailable, ExternalGpuBusy
from ...queue_demand import startup_demand
from ...settings import environment_gpu_pci
from ...storage import now, read_json, try_file_lock, write_json
from ..bridge.control import NOHUP, reap_on_exit
from ..hardware.probe import gpu_probe
from ..power import gate, guard
from ..process_identity import identity, matches
from .manager import ComfyUIManager


LOG = logging.getLogger(__name__)


def attempt_path(data):
    return data / 'bridge-worker/auto-start.json'


def manual_stop_path(data):
    return data / 'comfyui-service/manual-stop.json'


def read_manual_stop(data, current, epoch):
    try:
        record = read_json(manual_stop_path(data))
        if (record['service_instance_id'] == current['service_instance_id'] and record['boot_id'] == epoch['boot_id']
                and isinstance(record['created'], (int, float)) and isinstance(record['observed_at'], str)):
            return record
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def new_after_stop(created, stop):
    return not stop or (created is not None and created > stop['created'])


def read_attempt(data):
    try:
        record = read_json(attempt_path(data))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        return {}


def already_attempted(record, epoch, current, offset, manual_stop=None):
    if (record.get('epoch') != epoch or record.get('phase') not in ('starting', 'failed')
            or abs(record.get('resume_offset', offset) - offset) > 0.05):
        return False
    if manual_stop and manual_stop['observed_at'] > record.get('started_at', ''):
        return False
    verified = current.get('verification') or {}
    # Manual recovery can also end the stopped period, even if the worker
    # never observed that instance while it was running.
    return not (verified.get('success') is True
                and verified.get('verified_at', '') > record.get('started_at', ''))


def request_start(api, pci, worker, epoch, offset, pending_created=None):
    home = api.data / 'bridge-worker'
    with try_file_lock(home / 'auto-start.lock') as slot:
        if slot is None:
            return
        command = [NOHUP, sys.executable, '-m', __name__, '--root', str(api.root),
                   '--pci', pci, '--worker', str(worker['pid']), '--worker-start', worker['start_ticks'],
                   '--epoch', json.dumps(epoch), '--resume-offset', str(offset),
                   '--lock-fd', str(slot.fileno())]
        if pending_created is not None:
            command.extend(('--pending-created', str(pending_created)))
        try:
            with (home / 'worker.log').open('ab', buffering=0) as log:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                           stderr=subprocess.STDOUT, start_new_session=True,
                                           pass_fds=(slot.fileno(),))
        except OSError as exc:
            write_json(attempt_path(api.data), {
                'epoch': epoch, 'resume_offset': offset, 'started_at': now(),
                'phase': 'failed', 'reason': str(exc), 'observed_at': now(), 'log': str(home / 'worker.log'),
            })
            return
        reap_on_exit(process)


def start(api, pci, worker, epoch, offset, pending_created=None):
    from ..environment_monitor import ComfyMonitor

    home = api.data / 'bridge-worker'
    if (not api.settings['environment_monitor']['auto_start']
            or environment_gpu_pci(api.settings) not in (None, pci)):
        return
    monitor = ComfyMonitor(ComfyUIManager(api.root, settings=api.settings))
    operation = str(uuid.uuid4())
    record = {'epoch': epoch, 'resume_offset': offset, 'worker': worker, 'process': identity(os.getpid()), 'pci': pci,
              'started_at': now(), 'operation_id': operation, 'log': str(home / 'worker.log'),
              'sampled_pending_created': pending_created}
    prepared = False
    native = api.settings.get('omni', {}).get('enabled', False)
    stopped = {}

    def save(phase, reason=None):
        record.update(phase=phase, reason=reason, observed_at=now(), sampled_at=time.monotonic())
        write_json(attempt_path(api.data), record)

    def require_worker():
        gate.assert_allowed(api, epoch)
        if abs(gate.resume_offset() - offset) > 0.05:
            raise BackendUnavailable('The host resumed after automatic startup was requested')
        state = read_json(home / 'state.json')
        if state.get('phase') != 'running' or state.get('process') != worker or not matches(worker):
            raise BackendUnavailable('The requesting Bridge worker is no longer running')

    def require_demand(created):
        if created is None or not new_after_stop(created, stopped):
            raise BackendUnavailable('No eligible task is waiting after the operator stop')
        timeout = api.settings.get('wait_timeout')
        if timeout is not None and time.time() - created >= timeout:
            raise BackendUnavailable('The last pending task exceeded its environment wait timeout')

    def prepare(current):
        nonlocal prepared, stopped
        require_worker()
        stopped = read_manual_stop(api.data, current, epoch)
        if already_attempted(read_attempt(api.data), epoch, current, offset, stopped):
            raise BackendUnavailable('Automatic startup already attempted in this stopped period')
        with startup_demand(api.data, native=native) as created:
            require_demand(created)
        prepared = True
        save('checking')

    def before_launch():
        require_worker()
        gpu = gpu_probe(api.root, mode='idle', pci=pci)
        require_worker()
        if gpu['status'] == 'busy':
            raise ExternalGpuBusy()
        if gpu['status'] != 'idle':
            raise BackendUnavailable('The target GPU idle window could not be verified')
        with startup_demand(api.data, native=native, reserve=True) as created:
            require_worker()
            require_demand(created)
            save('starting')

    try:
        require_worker()
        with guard.hold(api, operation_id=operation, purpose='comfy_auto_start', expected_sleep_epoch=epoch):
            result = monitor.start_if_stopped(operation_id=operation, expected_sleep_epoch=epoch,
                                              prepare=prepare, before_launch=before_launch)
    except ExternalGpuBusy:
        save('deferred', ExternalGpuBusy.code)
    except (BackendUnavailable, sqlite3.Error) as exc:
        if prepared:
            save('deferred', str(exc))
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        if prepared:
            save('failed', str(exc))
        LOG.warning('ComfyUI demand startup did not complete: %s', exc)
    else:
        if prepared:
            save('ready' if result['ready'] else 'failed', result.get('message'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--pci', required=True)
    parser.add_argument('--worker', type=int, required=True)
    parser.add_argument('--worker-start', required=True)
    parser.add_argument('--epoch', type=json.loads, required=True)
    parser.add_argument('--resume-offset', type=float, required=True)
    parser.add_argument('--pending-created', type=float)
    parser.add_argument('--lock-fd', type=int, required=True)
    args = parser.parse_args()

    def deadline(*_):
        raise TimeoutError('ComfyUI demand startup exceeded its time budget')

    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(540)
    with os.fdopen(args.lock_fd, 'ab'):
        worker = identity(args.worker)
        if worker is not None and worker['start_ticks'] == args.worker_start and worker['boot_id'] == args.epoch['boot_id']:
            start(BackendContext(args.root), args.pci, worker, args.epoch, args.resume_offset, args.pending_created)


if __name__ == '__main__':
    main()
