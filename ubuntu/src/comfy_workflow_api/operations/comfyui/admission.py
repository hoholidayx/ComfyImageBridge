"""Short admission transactions shared by generation and the service manager."""
from contextlib import contextmanager
import fcntl
import os
from types import SimpleNamespace

from ...backend import BackendUnavailable
from ...storage import now, read_json, write_json
from ..power.gate import ANY_EPOCH, admission_lock, assert_allowed
from ..process_identity import identity
from .readiness import process_identity, process_matches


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


@contextmanager
def submission(api, task_id, operation_id, readiness=None):
    folder = api.data/'comfyui-service'
    reservation = folder/'inflight'/f'{operation_id}.json'
    with admission_lock(api):
        assert_allowed(api)
        gate = folder/'admission.json'
        if gate.exists():
            value = read_json(gate)
            if value.get('blocked', True):
                raise BackendUnavailable(f"Service management in progress ({value.get('operation_id', 'unknown')}); no generation submitted")
        service_instance_id = instance_id(api)
        if readiness is not None and not readiness(service_instance_id):
            raise BackendUnavailable('Managed ComfyUI render readiness is unavailable')
        write_json(reservation, {'operation_id': operation_id, 'task_id': task_id,
            'owner': identity(os.getpid()), 'created_at': now(), 'service_instance_id': service_instance_id})
    try:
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
        if gate.exists():
            prior = read_json(gate)
            if prior.get('blocked',True) and prior.get('operation_id') != operation_id:
                if not prior.get('owner') or process_matches(prior['owner']):
                    raise RuntimeError('Another service operation blocks new submissions')
        inflight = []
        for path in (folder/'inflight').glob('*.json'):
            reservation = read_json(path)
            if not reservation.get('owner') or process_matches(reservation['owner']):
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
