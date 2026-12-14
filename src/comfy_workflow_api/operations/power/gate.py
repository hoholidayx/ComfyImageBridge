"""Read and enforce the single persisted sleep gate and recovery epoch."""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
from pathlib import Path
import time

from ...backend import BackendUnavailable
from ...storage import read_json


ACTIVE_PHASES = {'preparing', 'sleeping', 'restoring', 'restored', 'restore_failed'}
ANY_EPOCH = object()
_authorization = ContextVar('sleep_cycle_authorization', default=None)


class SleepPending(BackendUnavailable):
    pass


def boot_id():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return None


def resume_offset():
    if hasattr(time, 'CLOCK_BOOTTIME'):
        return round(time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic(), 2)
    return 0


def home(api):
    return api.data/'sleep-cycle'


def status(api):
    """Read only; never clean up or infer completion from a PID or age."""
    path = home(api)/'state.json'
    if not path.exists():
        return {'success': True, 'active': False, 'state': 'idle', 'phase': 'idle'}
    try:
        value = read_json(path)
        if not isinstance(value, dict) or not value.get('cycle_token') or not value.get('boot_id'):
            raise ValueError('Malformed sleep cycle record')
    except (OSError, ValueError) as exc:
        return {'success': False, 'active': True, 'state': 'unknown', 'phase': 'unknown', 'error': str(exc)}
    current_boot = boot_id()
    stale = bool(current_boot and value['boot_id'] != current_boot)
    phase = value.get('phase', value.get('state', 'unknown'))
    return {**value, 'state': phase, 'phase': phase, 'stale_boot': stale,
            'active': not stale and phase not in ('complete', 'aborted')}


@contextmanager
def admission_lock(api):
    folder = api.data/'comfyui-service'
    folder.mkdir(parents=True, exist_ok=True)
    with (folder/'admission.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


@contextmanager
def control(api):
    home(api).mkdir(parents=True, exist_ok=True)
    with (home(api)/'control.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SleepPending('Another sleep-cycle operation is still running') from exc
        yield


def admission_epoch(api):
    """Fence delayed work across both completed sleep cycles and kernel boots."""
    return {'boot_id': boot_id(), 'cycle_token': status(api).get('cycle_token')}


def assert_allowed(api, expected_epoch=ANY_EPOCH):
    current = status(api)
    if expected_epoch is not ANY_EPOCH and expected_epoch != {
            'boot_id': boot_id(), 'cycle_token': current.get('cycle_token')}:
        raise SleepPending('Sleep cycle changed after this operation was dispatched; submit a new operation')
    if not current['active']:
        return
    expected = (str(api.data.resolve()), current.get('cycle_token'))
    if _authorization.get() != expected or not current.get('cycle_token'):
        raise SleepPending('Sleep cycle blocks new work: '+current['phase'])


@contextmanager
def internal(api, token):
    current = status(api)
    if not token or not current['active'] or current.get('cycle_token') != token:
        raise SleepPending('Sleep cycle token is no longer current')
    marker = _authorization.set((str(api.data.resolve()), token))
    try:
        yield
    finally:
        _authorization.reset(marker)


def gpu_probe_block_reason(data_dir, allow_during_restore):
    """Return the sleep phase or missing evidence that prevents a GPU probe."""
    current_boot = boot_id()
    if not current_boot:
        return 'current boot ID is unavailable'
    try:
        path = data_dir / 'sleep-cycle/state.json'
        if not path.exists():
            return None
        state = read_json(path)
        if (not isinstance(state, dict) or not state.get('cycle_token')
                or not isinstance(state.get('boot_id'), str) or not state['boot_id']):
            return 'unreadable sleep-cycle state'
    except (OSError, ValueError):
        return 'unreadable sleep-cycle state'
    phase = state.get('phase', state.get('state'))
    if phase not in ACTIVE_PHASES | {'complete', 'aborted'}:
        return 'unknown sleep-cycle phase'
    if state['boot_id'] != current_boot:
        return None
    if phase in ('preparing', 'sleeping') or (phase == 'restoring' and not allow_during_restore):
        return phase
    return None
