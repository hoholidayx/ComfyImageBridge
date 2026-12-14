"""Process-level AMD GPU activity from read-only driver counters."""
import os
from pathlib import Path
import time


def _process(proc):
    try:
        fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] != 'Z':
            return {'pid': int(proc.name), 'start_ticks': fields[19], 'uid': proc.stat().st_uid}
    except (OSError, ValueError, IndexError):
        pass
    return None


def _drm_counters(path, pci):
    fields = dict(line.split(':', 1) for line in path.read_text().splitlines() if ':' in line)
    if fields.get('drm-driver', '').strip() != 'amdgpu' or fields.get('drm-pdev', '').strip() != pci:
        return None, {}
    client = fields.get('drm-client-id', '').strip()
    engines = {}
    for key, value in fields.items():
        if key.startswith('drm-engine-') and not key.startswith('drm-engine-capacity-'):
            parts = value.split()
            if len(parts) == 2 and parts[1] == 'ns' and parts[0].isascii() and parts[0].isdecimal():
                engines[key] = int(parts[0])
    return client if client.isascii() and client.isdecimal() else None, engines


def drm_clients(pci, deadline, *, proc_root=Path('/proc'), sys_pci=Path('/sys/bus/pci/devices')):
    device_nodes = {f'/dev/dri/{node.name}' for node in (sys_pci / pci / 'drm').glob('*')
                    if node.name.startswith(('card', 'renderD'))}
    if not device_nodes:
        return []
    clients = []
    for proc in proc_root.iterdir():
        if not proc.name.isdecimal():
            continue
        if time.monotonic() >= deadline or len(clients) >= 256:
            break
        owner = _process(proc)
        if owner is None:
            continue
        records = {}
        try:
            for fd in (proc / 'fd').iterdir():
                if time.monotonic() >= deadline:
                    return clients
                try:
                    if os.readlink(fd) not in device_nodes:
                        continue
                    client, engines = _drm_counters(proc / 'fdinfo' / fd.name, pci)
                except (OSError, ValueError):
                    continue
                if client is not None and engines:
                    records[client] = {'client': 'drm:' + client, 'owner': owner, 'engines': engines}
        except OSError:
            continue
        if records and _process(proc) == owner:
            clients.extend(records.values())
    return clients[:256]


def amd_smi_clients(payload, before_ticks, *, proc_root=Path('/proc')):
    """Read a single BDF-selected AMD SMI process response."""
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        return []
    gpu = payload[0]
    entries = gpu.get('process_list', [gpu])
    if not isinstance(entries, list):
        return []
    clients = []
    for entry in entries[:256]:
        info = entry.get('process_info') if isinstance(entry, dict) else None
        if not isinstance(info, dict) or type(info.get('pid')) is not int or info['pid'] <= 0:
            continue
        pid = info['pid']
        owner = _process(proc_root / str(pid))
        if owner is None or int(owner['start_ticks']) > before_ticks:
            continue
        engines = {}
        usage = info.get('usage')
        if isinstance(usage, dict):
            for name, metric in usage.items():
                if (isinstance(metric, dict) and metric.get('unit') == 'ns'
                        and type(metric.get('value')) is int and metric['value'] >= 0):
                    engines[name] = metric['value']
        cu = info.get('cu_occupancy')
        if isinstance(cu, dict):
            cu = cu.get('value')
        clients.append({'client': f'amd-smi:{pid}', 'owner': owner, 'engines': engines,
                        'compute_active': type(cu) is int and 0 < cu <= 4096})
    return clients


def active_clients(previous, clients):
    """Return observed owners and the next counter baseline for this GPU."""
    current = {}
    for row in clients:
        key = row['client']
        if key in current and (current[key] is None or current[key]['owner'] != row['owner']):
            # Shared DRM descriptors cannot distinguish which owner submitted work.
            current[key] = None
        else:
            current[key] = row
    active = []
    for key, row in current.items():
        if row is None:
            continue
        prior = previous.get(key)
        advanced = False
        if prior and prior['owner'] == row['owner']:
            baseline = prior['engines']
            for name, value in row['engines'].items():
                if name in baseline:
                    advanced |= value > baseline[name]
                    row['engines'][name] = max(value, baseline[name])
        if advanced or row.get('compute_active'):
            active.append(row['owner'])
    return active, current
