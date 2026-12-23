"""Hold the active idle-sleep inhibitor across a request and its queued work."""
import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid
from ...client import Client
from ...backend import BackendUnavailable
from ...queue_demand import protects_work
from ...storage import now, read_json, write_json
from . import policy as sleep_policy
from .inhibitor import command as inhibitor_command, environment, inhibited
from .gate import ANY_EPOCH, admission_lock, assert_allowed
from ..process_identity import identity, matches, owner_state

_protected_task = ContextVar('sleep_guard_task', default=None)


def home(api):
    path = api.data / 'sleep-guard'
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def control(api):
    with (home(api)/'control.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def state(api):
    path = home(api)/'state.json'
    return read_json(path) if path.exists() else {}


def live_leases(api):
    result = []
    for path in (home(api)/'leases').glob('*.json'):
        try:
            value = read_json(path)
        except FileNotFoundError:
            continue  # The holder finished while sleep preparation inspected the directory.
        except (OSError, ValueError) as exc:
            result.append({'lease_id':path.stem,'owner_state':'unknown','error':str(exc)})
            continue
        if not isinstance(value, dict):
            result.append({'lease_id':path.stem, 'owner_state':'unknown', 'error':'Lease is not an object'})
            continue
        owner = value.get('owner')
        if matches(owner):
            result.append(value)
        elif owner_state(owner) is False:
            path.unlink(missing_ok=True)
        else:
            result.append({**value, 'owner_state':'unknown'})
    return result


def policy_for(api):
    if api.settings.get('sleep_guard', {}).get('enabled') is not True:
        return 'disabled'
    return sleep_policy.detect(environment())


def status(api, *, policy=None):
    current = state(api)
    running = matches(current.get('supervisor')) and matches(current.get('worker'))
    result = {**current, 'running': running, 'inhibited': False,
              'idle_sleep_policy': policy if policy is not None else policy_for(api),
              'log': str(home(api)/'guard.log')}
    from ...task_diagnostics import seconds
    lease_details = []
    for path in (home(api)/'leases').glob('*.json'):
        try:
            value = read_json(path)
            if not isinstance(value, dict):
                raise ValueError('Lease is not an object')
            alive = owner_state(value.get('owner'))
            age = round(seconds(value.get('created_at')), 3)
            lease_details.append({**value, 'owner_alive': alive, 'age_seconds': age,
                                  'age_warning': age >= 600})
        except (OSError, ValueError) as exc:
            lease_details.append({'lease_id':path.stem, 'owner_alive':None, 'error':str(exc)})
    result.update(observed_at=now(), lease_details=lease_details,
                  leases=sum(v.get('owner_alive') is not False for v in lease_details),
                  stale=not running, heartbeat_at=current.get('heartbeat'))
    if current.get('token'):
        try:
            result['inhibited'] = inhibited(current['token'], current.get('driver', 'gnome'))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            result['inhibited'] = None
            result['health_error'] = str(exc)
    return result


def start(api, *, policy=None):
    driver = policy if policy is not None else policy_for(api)
    if driver not in sleep_policy.GUARDS:
        return status(api, policy=driver)
    deadline = time.monotonic()+12
    launched_token = None
    while time.monotonic() < deadline:
        with control(api):
            current = state(api)
            active = matches(current.get('supervisor'))
            if launched_token and current.get('token') == launched_token and not active:
                raise RuntimeError('Sleep inhibitor exited before becoming ready; see '+str(home(api)/'guard.log'))
            if active and current.get('phase') in ('watching', 'starting'):
                if current['base_url'] != api.client.base_url:
                    raise RuntimeError('Sleep guard is bound to a different API URL')
                if current.get('driver', 'gnome') != driver:
                    raise RuntimeError('Active inhibitor belongs to a different idle-sleep policy')
                token = current['token']
            elif active:
                token = None  # let an exiting guard finish before replacing it
            else:
                token = uuid.uuid4().hex
                command = inhibitor_command(driver, token) + [
                    sys.executable, '-m', 'comfy_workflow_api.operations.power.guard', '--root', str(api.root),
                    '--base-url', api.client.base_url, '--worker', '--token', token]
                with (home(api)/'guard.log').open('ab', buffering=0) as log:
                    process = subprocess.Popen(['/usr/bin/nohup', *command], cwd=api.root,
                        env=environment(), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        start_new_session=True)
                # Wait for nohup to exec while holding the control lock. A concurrent
                # caller must never mistake the short-lived launcher for a stale PID.
                launched = time.monotonic()
                while True:
                    saved = identity(process.pid)
                    if saved and saved['command'] == command:
                        break
                    if process.poll() is not None or time.monotonic()-launched > 3:
                        raise RuntimeError('Sleep guard launcher failed; see '+str(home(api)/'guard.log'))
                    time.sleep(.02)
                write_json(home(api)/'state.json', {'token': token, 'driver': driver, 'phase': 'starting', 'base_url': api.client.base_url,
                    'supervisor': saved, 'created_at': now(), 'ready': False})
                launched_token = token
        if token:
            current = status(api, policy=driver)
            if current.get('token') == token and current.get('ready') and current['running']:
                if not current['inhibited']:
                    raise RuntimeError(f'{driver} did not grant the requested sleep/idle inhibitor')
                return current
        time.sleep(.1)
    raise RuntimeError('Sleep guard did not become ready; no job submitted. See '+str(home(api)/'guard.log'))


@contextmanager
def hold(api, operation_id=None, task_id=None, service_instance_id=None, purpose=None,
         expected_sleep_epoch=ANY_EPOCH):
    policy = policy_for(api)
    if policy not in sleep_policy.GUARDS:
        with admission_lock(api):
            assert_allowed(api, expected_sleep_epoch)
        yield
        return
    lease = uuid.uuid4().hex
    path = home(api)/'leases'/f'{lease}.json'
    with control(api), admission_lock(api):
        assert_allowed(api, expected_sleep_epoch)
        write_json(path, {'lease_id': lease, 'owner': identity(os.getpid()), 'created_at': now(),
            'operation_id': operation_id or str(uuid.uuid4()), 'task_id': task_id,
            'service_instance_id': service_instance_id, 'purpose': purpose or 'request'})
    try:
        try:
            start(api, policy=policy)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if policy_for(api) in sleep_policy.GUARDS:
                raise BackendUnavailable('An enabled idle-sleep timer requires a verified inhibitor') from exc
        else:
            binding = _protected_task.set((api, task_id))
            try:
                yield
            finally:
                _protected_task.reset(binding)
            return
    finally:
        with control(api):
            path.unlink(missing_ok=True)
    with admission_lock(api):
        assert_allowed(api, expected_sleep_epoch)
    yield


def ticket(api, task_id, remove=False):
    path = api.data/'sleep-guard'/'tickets'/f'{task_id}.json'
    if remove:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).warning('Could not remove sleep guard ticket %s', task_id)
    elif _protected_task.get() == (api, task_id):
        from ..comfyui.admission import instance_id
        with control(api):
            write_json(path, {'task_id': task_id, 'created_at': now(), 'service_instance_id': instance_id(api)})


def maintain_queue(api, epoch):
    """Reacquire the policy's inhibitor when a detached guard has exited with work pending."""
    if not api.settings.get('sleep_guard', {}).get('enabled') or not protects_work(api.data):
        return
    path = api.data / 'sleep-guard/state.json'
    current = read_json(path) if path.exists() else {}
    if current.get('phase') == 'watching' and matches(current.get('worker')) and matches(current.get('supervisor')):
        return
    with hold(api, purpose='queue_recovery', expected_sleep_epoch=epoch):
        pass  # The detached worker inherits coverage by reading the durable queues.


def stop(api, force=False):
    policy = policy_for(api)
    with control(api):
        current = status(api, policy=policy)
        if not current['running']:
            if current.get('phase') not in (None, 'stopped'):
                raise RuntimeError('Recorded process identity no longer matches; refusing to signal any PID')
            return current
        if not force:
            protected = live_leases(api) or protects_work(api.data)
            if not protected:
                queue = api.client.request('/queue')
                protected = any(queue.get(k) for k in ('queue_running', 'queue_pending'))
            if protected:
                raise RuntimeError('Guard protects active work; stop refused (explicit --force stops only the guard)')
        # Exact PID, birth time, UID and argv were checked immediately before signalling.
        if not matches(current['worker']):
            raise RuntimeError('Worker identity changed; refusing to signal')
        os.kill(current['worker']['pid'], signal.SIGTERM)
    deadline = time.monotonic()+10
    while time.monotonic() < deadline:
        if not matches(current['worker']) and not matches(current['supervisor']):
            return status(api)
        time.sleep(.1)
    raise RuntimeError('Guard did not stop within 10 seconds; no unrelated processes were signalled')


def worker(api, token):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    stopping = False
    def on_stop(signum, frame):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    with (home(api)/'worker.lock').open('a') as singleton:
        fcntl.flock(singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with control(api):
            current = state(api)
            if current.get('token') != token or not matches(current.get('supervisor')):
                raise RuntimeError('Launcher identity or token mismatch')
            current.update(phase='watching', ready=True, worker=identity(os.getpid()), heartbeat=now())
            write_json(home(api)/'state.json', current)
            print(json.dumps({'time': now(), 'started': True, 'token': token,
                              'worker': current['worker']['pid'], 'base_url': api.client.base_url}), flush=True)
        settings = api.settings['sleep_guard']
        client = Client(api.client.base_url, timeout=3)
        last_busy = time.monotonic()
        saw_busy = False
        from ..comfyui import admission, task_observer
        from ..environment_monitor import fresh_environment
        observed_instance = admission.instance_id(api)
        last_observation = 0
        reason = 'stopped_by_operator'
        try:
            while not stopping:
                with control(api):
                    leases = live_leases(api)
                    try:
                        bridge_busy = protects_work(api.data)
                        bridge_error = None
                    except BackendUnavailable as exc:
                        bridge_busy = None
                        bridge_error = str(exc)
                    tickets = list((home(api)/'tickets').glob('*.json'))
                    # Only verified termination of the exact bound instance can
                    # retire queue memory. Network errors or lease age cannot.
                    if admission.retired(api, observed_instance):
                        saw_busy = False
                        observed_instance = admission.instance_id(api)
                    retained_tickets = []
                    for path in tickets:
                        try:
                            value = read_json(path)
                            if admission.retired(api, value.get('service_instance_id')):
                                path.unlink(missing_ok=True)
                            else:
                                retained_tickets.append(path)
                        except (OSError, ValueError):
                            retained_tickets.append(path)
                    tickets = retained_tickets
                    error = None
                    try:
                        queue = client.request('/queue')
                        busy = any(queue.get(k) for k in ('queue_running', 'queue_pending'))
                        saw_busy = busy
                        observed_instance = admission.instance_id(api)
                        if busy and time.monotonic()-last_observation >= 5:
                            environment = fresh_environment(api.data)
                            if (environment is None or environment.get('base_url') != client.base_url
                                    or environment.get('queue') is None):
                                task_observer.observe(api, queue)
                            last_observation = time.monotonic()
                        if not busy and not leases and bridge_busy is False:
                            for path in tickets:
                                path.unlink(missing_ok=True)
                            tickets = []
                    except Exception as exc:
                        busy = None
                        error = str(exc)
                    protected = bool(leases or bridge_busy is not False or busy or (busy is None and (tickets or saw_busy)))
                    if protected:
                        last_busy = time.monotonic()
                    current = state(api)
                    if current.get('token') != token:
                        raise RuntimeError('Guard token replaced unexpectedly')
                    current.update(heartbeat=now(), service_instance_id=observed_instance, leases=len(leases), queued_or_running=busy,
                        outstanding_tickets=len(tickets), queue_error=error,
                        bridge_queue_active=bridge_busy, bridge_queue_error=bridge_error)
                    if not protected and time.monotonic()-last_busy >= settings['idle_grace_seconds']:
                        reason = 'queue_empty_and_no_requests'
                        current.update(phase='exiting', ready=False)
                        write_json(home(api)/'state.json', current)
                        break
                    write_json(home(api)/'state.json', current)
                time.sleep(settings['poll_seconds'])
        finally:
            with control(api):
                current = state(api)
                if current.get('token') == token:
                    current.update(phase='stopped', ready=False, stopped_at=now(), reason=reason)
                    write_json(home(api)/'state.json', current)
            print(json.dumps({'time': now(), 'released': True, 'reason': reason}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--worker', action='store_true', required=True)
    parser.add_argument('--token', required=True)
    args = parser.parse_args()
    from ...backend import BackendContext
    worker(BackendContext(args.root, args.base_url), args.token)


if __name__ == '__main__':
    raise SystemExit(main())
