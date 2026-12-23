"""Coordinate one system-managed sleep/resume cycle.

The system runner owns systemctl. This module runs as the ComfyUI user and
never exposes its internal authorization through the remote tool contract.
"""
import argparse
from datetime import datetime
import fcntl
import json
import signal
import time
import uuid

from ...backend import BackendContext
from ...queue_demand import protects_work
from ...storage import now, read_json, write_json
from ..comfyui import admission
from ..process_identity import owner_state
from . import gate, guard


class RestoreDeadline(BaseException):
    """Unwind management locks before systemd's outer startup timeout."""


class PrepareDeadline(BaseException):
    """Record uncertain shutdown before the root runner's outer timeout."""


class RetryDeadline(BaseException):
    """Leave a failed cycle gated if owned-process cleanup takes too long."""


def _save(api, value, phase, **updates):
    value = {**value, **updates, 'phase': phase, 'state': phase, 'updated_at': now()}
    write_json(gate.home(api)/'state.json', value)
    return {**value, 'active': phase in gate.ACTIVE_PHASES}


def _event(api, kind, value):
    try:
        from ..hardware.events import queue_event
        queue_event(api.root, kind, {key: value.get(key) for key in
                    ('cycle_token', 'phase', 'was_running', 'error', 'service_instance_id')})
    except Exception as exc:
        value['notification_error'] = str(exc)
        with gate.admission_lock(api):
            current = gate.status(api)
            if current.get('cycle_token') == value.get('cycle_token'):
                write_json(gate.home(api)/'state.json', {**current, 'notification_error': str(exc)})
    return value


def _current(api, token=None):
    value = gate.status(api)
    if not value['active'] or not value.get('cycle_token'):
        raise gate.SleepPending('No current sleep cycle')
    if token is not None and token != value['cycle_token']:
        raise gate.SleepPending('Sleep cycle token changed; no action taken')
    return value


def _stopped(current):
    recorded = bool(current.get('process') or current.get('managed_processes'))
    return (not current.get('owned_process_running') and not current.get('listeners')
            and (not recorded or current.get('processes_exited') is True))


def quiesce_gpu(api, timeout_seconds=6):
    """Wait for an already-running probe, never synchronously reap it."""
    folder = api.data/'hardware-probe'
    folder.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic()+timeout_seconds
    for path in (folder/'gpu.lock', folder/'thermal.lock'):
        with path.open('ab') as descriptor:
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline-time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('GPU probe is still running; sleep refused without waiting for a stuck driver')
                    time.sleep(min(.05, remaining))


def pre(api, manager):
    with gate.control(api):
        with gate.admission_lock(api):
            if gate.status(api)['active']:
                raise gate.SleepPending('Previous sleep cycle has not finished')
            folder = api.data/'comfyui-service'
            if admission.blocking_operation(folder) is not None:
                raise gate.SleepPending('A service operation still holds admission')
            for reservations in ('inflight', 'enqueuing'):
                for path in (folder / reservations).glob('*.json'):
                    if owner_state(read_json(path).get('owner')) is not False:
                        raise gate.SleepPending('SDK submission is still in flight')
                    path.unlink(missing_ok=True)
            if protects_work(api.data):
                raise gate.SleepPending('Bridge has queued or dispatching tasks')
            # A new lease must take admission_lock. Existing holders may finish as we read.
            if guard.live_leases(api):
                raise gate.SleepPending('An active request still holds a sleep lease')
            identity = gate.boot_id()
            if not identity:
                raise RuntimeError('Cannot identify the current kernel boot')
            value = _save(api, {'cycle_token': str(uuid.uuid4()), 'boot_id': identity,
                               'created_at': now(), 'success': False, 'was_running': False,
                               'stop_started': False, 'stop_confirmed': False}, 'preparing')
        try:
            quiesce_gpu(api)
            current = manager.status()
            if current.get('listeners') and not current.get('owned_listener'):
                raise gate.SleepPending('Foreign or unreadable listener; sleep refused')
            running = bool(current.get('owned_process_running'))
            value = _save(api, value, 'preparing', was_running=running,
                          service_instance_id=current.get('service_instance_id'))
            if running and (not current.get('queue_known') or manager.queue_ids(current) != []):
                raise gate.SleepPending('ComfyUI queue is busy or unknown; sleep refused')
            if running:
                value = _save(api, value, 'preparing', stop_started=True)
                with gate.internal(api, value['cycle_token']):
                    stopped = manager.execute('stop')
                if stopped.get('busy'):
                    if _shutdown_never_started(value, stopped):
                        value = _save(api, value, 'preparing', stop_started=False)
                    raise gate.SleepPending('New generation appeared during shutdown; sleep refused')
                if stopped.get('blocked') or not _stopped(stopped):
                    raise RuntimeError('Managed process termination was not confirmed; sleep refused')
            if not _stopped(manager.status()):
                raise RuntimeError('Process or listener appeared during sleep preparation')
            value = _save(api, value, 'sleeping', stop_confirmed=True, success=True)
            return value
        except BaseException as exc:
            # An uncertain partial shutdown must keep clients out. No age-based
            # cleanup can prove the old process or GPU context ended.
            with gate.admission_lock(api):
                phase = 'restore_failed' if value.get('stop_started') else 'aborted'
                value = _save(api, value, phase, success=False, error=str(exc) or type(exc).__name__)
            _event(api, 'sleep_prepare_failed', value)
            raise


def _gpu_ready(probe):
    return probe.get('status') == 'ok' and not probe.get('paused', False)


def resume_owner(api, manager, token=None, gpu_wait_seconds=120):
    from ..comfyui import thermal_monitor
    from ..hardware.probe import gpu_probe
    with gate.control(api):
        value = _current(api, token)
        if value['phase'] == 'restored':
            return value
        if value['phase'] not in ('sleeping', 'restoring'):
            raise gate.SleepPending('Recovery requires an explicit retry after failure')
        value = _save(api, value, 'restoring', success=False, restore_started_at=now())
        try:
            if not value.get('stop_confirmed'):
                raise RuntimeError('Pre-sleep process termination was not confirmed')
            if not value['was_running']:
                return _save(api, value, 'restored', success=True)
            deadline = time.monotonic()+gpu_wait_seconds
            consecutive = 0
            while time.monotonic() < deadline:
                if thermal_monitor.status(api.data)['cooling']:
                    thermal_monitor.maintain(api)
                sample = gpu_probe(api.root, timeout_seconds=min(5, deadline-time.monotonic()),
                                   allow_during_restore=True)
                cooling = thermal_monitor.status(api.data)['cooling']
                consecutive = consecutive+1 if _gpu_ready(sample) and not cooling else 0
                value = _save(api, value, 'restoring', gpu_sample=sample,
                              consecutive_healthy_samples=consecutive, thermal_cooldown=cooling)
                if consecutive >= 3:
                    break
                time.sleep(min(3, max(0, deadline-time.monotonic())))
            else:
                raise TimeoutError('GPU did not produce three healthy samples within the resume deadline')
            with gate.internal(api, value['cycle_token']):
                result = manager.execute('ensure_ready')
            if not result.get('ready'):
                raise RuntimeError(result.get('message') or 'Fresh ComfyUI render verification failed')
            return _save(api, value, 'restored', success=True,
                         restored_instance_id=result.get('service_instance_id'), restored_at=now())
        except BaseException as exc:
            value = _save(api, value, 'restore_failed', success=False,
                          error=str(exc) or type(exc).__name__)
            return _event(api, 'sleep_restore_failed', value)


def finalize(api, manager, token):
    if not token:
        raise ValueError('finalize requires --token from the matching pre result')
    with gate.control(api), gate.admission_lock(api):
        value = _current(api, token)
        current = manager.status()
        if value['was_running']:
            if value['phase'] != 'restored' or not value.get('success') or not current.get('ready'):
                raise gate.SleepPending('Resume owner has not completed current render verification')
            if current.get('service_instance_id') != value.get('restored_instance_id'):
                raise gate.SleepPending('Restored service instance changed before finalization')
        elif not value.get('stop_confirmed') or not _stopped(current):
            raise gate.SleepPending('Originally stopped service unexpectedly became active')
        value = _save(api, value, 'complete', success=True, finished_at=now())
    return _event(api, 'sleep_restore_complete', value)


def retry(api, manager, token=None):
    with gate.control(api):
        value = _current(api, token)
        if value['phase'] != 'restore_failed':
            raise gate.SleepPending('Only a failed restoration can be retried')
        current = manager.status()
        if current.get('listeners') and not current.get('owned_listener'):
            raise gate.SleepPending('Foreign or unreadable listener prevents retry')
        if current.get('owned_process_running'):
            with gate.internal(api, value['cycle_token']):
                stopped = manager.execute('stop')
            if stopped.get('busy') or stopped.get('blocked') or not _stopped(stopped):
                raise gate.SleepPending('Old owned instance could not be stopped safely')
        with gate.admission_lock(api):
            if not _stopped(manager.status()):
                raise gate.SleepPending('Old instance termination is not confirmed')
            return _save(api, value, 'restoring', success=True, stop_confirmed=True,
                         retry_requested_at=now(), needs_restore=bool(value['was_running']))


def fail(api, token, reason):
    """Coordinator failure receipt only; never signal or release admission."""
    if not token:
        raise ValueError('fail requires --token from the matching pre result')
    with gate.control(api), gate.admission_lock(api):
        value = _current(api, token)
        value = _save(api, value, 'restore_failed', success=False,
                      error=str(reason or 'Recovery coordinator failed')[:2000])
    return _event(api, 'sleep_restore_failed', value)


def abort(api, manager, token=None):
    with gate.control(api), gate.admission_lock(api):
        value = _current(api, token)
        current = manager.status()
        if value.get('stop_started') and not value.get('stop_confirmed'):
            if _shutdown_never_started(value, current):
                return _save(api, value, 'aborted', success=True, needs_restore=False,
                             stop_started=False, aborted_before_signal=True)
            raise gate.SleepPending('Shutdown is uncertain; cannot release admission or start another instance')
        if value.get('was_running') and value.get('stop_confirmed'):
            if not _stopped(current):
                raise gate.SleepPending('A process is still running; cannot dispatch another restoration')
            return _save(api, value, 'restoring', success=True, needs_restore=True,
                         abort_requested_at=now())
        return _save(api, value, 'aborted', success=True, needs_restore=False)


def _shutdown_never_started(value, current):
    """Only fresh same-instance readiness can disprove an attempted shutdown."""
    if (current.get('ready') is not True or current.get('recorded_phase') != 'running'
            or not value.get('service_instance_id')
            or current.get('service_instance_id') != value['service_instance_id']):
        return False
    try:
        beginning = datetime.fromisoformat(value['created_at'])
        signals = current.get('signals', [])
        if not isinstance(signals, list):
            return False
        for sent in signals:
            if datetime.fromisoformat(sent['at']) >= beginning:
                return False
        shutdown = current.get('graceful_shutdown')
        if shutdown is not None and datetime.fromisoformat(shutdown['started_at']) >= beginning:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--token')
    parser.add_argument('--reason')
    parser.add_argument('action', choices=('pre', 'resume-owner', 'finalize', 'status', 'retry', 'abort', 'fail'))
    args = parser.parse_args()
    api = BackendContext(args.root)
    if args.action == 'status':
        print(json.dumps(gate.status(api), ensure_ascii=False))
        return 0
    previous_alarm = None
    if args.action in ('resume-owner', 'pre', 'retry'):
        def deadline(_signal, _frame):
            if args.action == 'pre':
                raise PrepareDeadline('Sleep preparation exceeded its 150 second internal budget')
            if args.action == 'retry':
                raise RetryDeadline('Recovery cleanup exceeded its 150 second internal budget')
            raise RestoreDeadline('Resume exceeded its 540 second internal budget')
        previous_alarm = signal.signal(signal.SIGALRM, deadline)
        signal.alarm(540 if args.action == 'resume-owner' else 150)
    try:
        from ..comfyui.manager import ComfyUIManager
        from ..environment_monitor import ComfyMonitor

        manager = ComfyMonitor(ComfyUIManager(api.root, settings=api.settings))
        if args.action == 'pre':
            result = pre(api, manager)
        elif args.action == 'resume-owner':
            result = resume_owner(api, manager, args.token)
        elif args.action == 'finalize':
            result = finalize(api, manager, args.token)
        elif args.action == 'retry':
            result = retry(api, manager, args.token)
        elif args.action == 'fail':
            result = fail(api, args.token, args.reason)
        else:
            result = abort(api, manager, args.token)
        print(json.dumps(result, ensure_ascii=False))
        # Handled restore failures intentionally keep the owner cgroup active.
        return 0 if args.action == 'resume-owner' or result.get('success', False) else 1
    except (Exception, PrepareDeadline, RestoreDeadline, RetryDeadline) as exc:
        if isinstance(exc, RetryDeadline):
            fail(api, args.token, str(exc))
        print(json.dumps({**gate.status(api), 'success': False, 'error': str(exc)}, ensure_ascii=False))
        return 1
    finally:
        if previous_alarm is not None:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous_alarm)


if __name__ == '__main__':
    raise SystemExit(main())
