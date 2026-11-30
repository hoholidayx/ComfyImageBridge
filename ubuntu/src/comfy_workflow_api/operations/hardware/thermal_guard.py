"""Task-scoped AMD temperature rules sourced from the verified Omni runner."""
import datetime as dt
import json
from pathlib import Path
import time
import uuid

warning_temperature = 97
hotspot_cutoff = 100
edge_cutoff = 90
minimum_ram = 512 * 1024**2


def sample(pci):
    stamp = time.monotonic()
    row = {
        'UTC': dt.datetime.now(dt.timezone.utc).isoformat(),
        'monotonic_s': stamp,
        'temperatures': {},
        'errors': {},
    }

    def read(path, convert=int):
        try:
            return convert(path.read_text().strip())
        except (OSError, ValueError) as exc:
            row['errors'][path.name] = type(exc).__name__
            return None

    row['runtime_status'] = read(pci / 'power/runtime_status', str)
    if row['runtime_status'] == 'active':
        sensors = list((pci / 'hwmon').glob('hwmon*'))
        if len(sensors) == 1 and read(sensors[0] / 'name', str) == 'amdgpu':
            for label in sensors[0].glob('temp*_label'):
                name = read(label, str)
                value = read(label.with_name(label.name.replace('_label', '_input')))
                if name in ('junction', 'edge', 'mem') and value is not None and 0 < value < 150000:
                    row['temperatures'][name] = value / 1000
        else:
            row['errors']['hwmon'] = 'Expected one amdgpu sensor group'
    for line in (read(Path('/proc/meminfo'), str) or '').splitlines():
        name, _, value = line.partition(':')
        if name == 'MemAvailable':
            row[name] = int(value.split()[0]) * 1024
            break
    row['read_duration_s'] = time.monotonic() - stamp
    row['thermal_fresh'] = row['read_duration_s'] < 1 and all(
        name in row['temperatures'] for name in ('junction', 'edge', 'mem')
    )
    return row


class Guard:
    def __init__(self):
        self.hot_since = self.lost_since = self.previous = self.hotspot_since = None
        self.warned = False

    def evaluate(self, reading):
        stamp = reading['monotonic_s']
        hotspot = reading['temperatures'].get('junction')
        edge = reading['temperatures'].get('edge')
        if reading.get('read_duration_s', 0) < 1 and edge is not None and edge >= edge_cutoff:
            return 'stop', 'edge >=90 C'
        if reading.get('MemAvailable', minimum_ram) < minimum_ram:
            return 'stop', 'MemAvailable <512 MiB'
        gap = 0 if self.previous is None else stamp - self.previous
        if self.previous is not None and (gap <= 0 or gap > 1.75):
            self.hotspot_since = None
        self.previous = stamp
        if gap > 2.5:
            self.hot_since = None
            if gap >= 3:
                return 'stop', 'telemetry gap >=3 s'
        if not reading.get('thermal_fresh') or 'MemAvailable' not in reading:
            self.hot_since = self.hotspot_since = None
            if self.lost_since is None:
                self.lost_since = stamp
            if stamp - self.lost_since >= 3:
                return 'stop', 'unhealthy thermal/RAM telemetry >=3 s'
            return None, None
        self.lost_since = None
        if hotspot <= hotspot_cutoff:
            self.hotspot_since = None
        elif self.hotspot_since is None:
            self.hotspot_since = stamp
        elif stamp - self.hotspot_since >= 10:
            return 'stop', 'junction >100 C continuously for >=10 s'
        if hotspot < warning_temperature:
            self.hot_since = None
            return None, None
        if self.hot_since is None:
            self.hot_since = stamp
        if stamp - self.hot_since >= 5 and not self.warned:
            self.warned = True
            return 'warn', 'junction >=97 C for >=5 s'
        return None, None


def classify(prompt, history, queue):
    own = history.get(prompt)
    if own:
        state = own.get('status', {})
        if any(event and event[0] == 'execution_interrupted' for event in state.get('messages', [])):
            return 'interrupted'
        if state.get('completed') and state.get('status_str') == 'success':
            return 'completed_before_cancel'
        if state.get('status_str') == 'error':
            return 'execution_error'
    if any(prompt == row[1] for key in ('queue_running', 'queue_pending') for row in queue[key]):
        return 'still_in_queue'
    return 'not_in_queue_no_terminal_history'


def cancel_owned(prompt, owned_prompt, receipt, call, sleep=time.sleep, clock=time.monotonic):
    if prompt != owned_prompt or str(uuid.UUID(prompt)) != prompt:
        raise ValueError('Refusing non-owned job ID')
    result = {'own_prompt_id': prompt, 'observations': [], 'status': 'unknown'}
    try:
        result['server_ack'] = call('/api/jobs/' + prompt + '/cancel', {})
    except (OSError, RuntimeError, ValueError) as exc:
        result['post_error'] = type(exc).__name__
    deadline = clock() + 12
    empty = 0
    while clock() < deadline:
        try:
            state = classify(prompt, call('/history/' + prompt), call('/queue'))
            result['observations'].append(state)
            if state in ('interrupted', 'execution_error', 'completed_before_cancel'):
                result['status'] = state
                break
            if state == 'not_in_queue_no_terminal_history':
                empty += 1
                if empty >= 3 and result.get('server_ack', {}).get('cancelled') is True:
                    result['status'] = 'removed_without_terminal_history'
                    break
            else:
                empty = 0
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError):
            empty = 0
        sleep(1)
    receipt.write_text(json.dumps(result, indent=2))
    return result


def tick(guard, reading, task, prompt, scope, cancel):
    state, reason = guard.evaluate(reading)
    if state is None:
        return None
    event = {'severity': state, 'reason': reason, 'sample': reading, 'prompt_id': prompt}
    with (scope / (task + '-thermal-events.jsonl')).open('a') as stream:
        stream.write(json.dumps(event) + '\n')
    if state == 'stop':
        return reason, cancel(scope / (task + '-cancel-receipt.json'))
    return None
