"""Short admission transactions shared by generation and the service manager."""
from contextlib import contextmanager
import fcntl
import os
from types import SimpleNamespace

from ...backend import BackendUnavailable
from ...storage import now, read_json, write_json
from ..power.gate import ANY_EPOCH, admission_lock, assert_allowed
from ..process_identity import identity, owner_state
from .readiness import process_identity


def service_state(api):
    path = api.data/'comfyui-service/state.json'
    try:
        return read_json(path) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def instance_id(api):
    return service_state(api).get('service_instance_id')


def retired(api, service_instance_id):
    if not service_instance_id:
        return None
    for path in (api.data/'comfyui-service/retired-instances').glob('*.json'):
        try:
            value = read_json(path)
            if value.get('service_instance_id') == service_instance_id and value.get('verified') is True:
                return value
        except (OSError, ValueError):
            continue
    return None


def blocking_operation(folder):
    """Caller holds admission.lock. Retire a reservation only on positive owner evidence."""
    path = folder / 'admission.json'
    try:
        record = read_json(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {'owner_state': 'unknown'}
    if not isinstance(record, dict):
        return {'owner_state': 'unknown'}
    if not record.get('blocked', True):
        return None
    alive = owner_state(record.get('owner'))
    if alive is False:
        path.unlink()
        return None
    return {**record, 'owner_state': 'live' if alive else 'unknown'}


@contextmanager
def enqueue(api, task_id, operation_id):
    path = api.data / 'comfyui-service' / 'enqueuing' / f'{operation_id}.json'
    with admission_lock(api):
        assert_allowed(api)
        write_json(path, {'task_id': task_id, 'owner': identity(os.getpid()), 'created_at': now()})
    try:
        yield
    finally:
        with admission_lock(api):
            path.unlink(missing_ok=True)


@contextmanager
def submission(api, task_id, operation_id, readiness=None):
    folder = api.data/'comfyui-service'
    reservation = folder/'inflight'/f'{operation_id}.json'
    with admission_lock(api):
        assert_allowed(api)
        value = blocking_operation(folder)
        if value is not None:
            raise BackendUnavailable(f"Service management in progress ({value.get('operation_id', 'unknown')}); no generation submitted")
        service_instance_id = instance_id(api)
        write_json(reservation, {'operation_id': operation_id, 'task_id': task_id,
            'owner': identity(os.getpid()), 'created_at': now(), 'service_instance_id': service_instance_id})
    try:
        # The reservation fences management and sleep while readiness performs network I/O.
        if readiness is not None and not readiness(service_instance_id):
            raise BackendUnavailable('Managed ComfyUI render readiness is unavailable')
        yield service_instance_id
    finally:
        with admission_lock(api):
            reservation.unlink(missing_ok=True)


def invalidate(api, state, reason):
    """Record fresh failed-render evidence without racing service state writes."""
    service_instance_id = state.get('service_instance_id')
    if not isinstance(service_instance_id, str) or not service_instance_id or '/' in service_instance_id or '\\' in service_instance_id or '\0' in service_instance_id:
        return None
    folder = api.data/'comfyui-service'
    folder.mkdir(parents=True, exist_ok=True)
    observed = now()
    value = {'service_instance_id':service_instance_id, 'observed_at':observed,
             'task_id':state.get('task_id'), 'prompt_id':state.get('prompt_id'), 'reason':reason}
    with (folder/'invalidation.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        path = folder/'invalidations'/f'{service_instance_id}.json'
        previous = read_json(path) if path.exists() else {}
        if not previous.get('observed_at') or previous['observed_at'] <= observed:
            write_json(path, value)
    return value


@contextmanager
def management(data_root, operation_id, expected_sleep_epoch=ANY_EPOCH):
    context = SimpleNamespace(data=data_root)
    folder = data_root / 'comfyui-service'
    gate = folder / 'admission.json'
    with admission_lock(context):
        assert_allowed(context, expected_sleep_epoch)
        prior = blocking_operation(folder)
        if prior is not None and prior.get('operation_id') != operation_id:
            raise RuntimeError('Another service operation blocks new submissions')
        inflight = []
        for path in (folder/'inflight').glob('*.json'):
            reservation = read_json(path)
            if owner_state(reservation.get('owner')) is not False:
                inflight.append(reservation)
        if inflight:
            raise RuntimeError('SDK submissions are in flight; retry recovery after their bounded operations complete')
        write_json(gate, {'blocked':True, 'operation_id':operation_id, 'owner':process_identity(os.getpid()), 'created_at':now()})
    try:
        yield
    finally:
        with admission_lock(context):
            if gate.exists() and read_json(gate).get('operation_id') == operation_id:
                gate.unlink()
