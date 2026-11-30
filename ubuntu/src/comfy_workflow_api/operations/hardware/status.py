"""Read cached hardware observations without starting a monitor or probe."""
import os
import time

from ...storage import read_json
from ..process_identity import identity
from .config import configuration, smtp_configuration
from .events import read_backlog


UNIT = 'myhermes2comfy-monitor.service'


def _matches(saved):
    return bool(saved and saved.get('uid') == os.getuid() and identity(saved.get('pid')) == saved)


def status(root):
    """Read cached observations only: never mkdir, sample hardware or send mail."""
    config, folder = configuration(root)
    try:
        snapshot = read_json(folder/'health.json')
    except (OSError, ValueError):
        snapshot = {}
    private, error = smtp_configuration(root, config)
    delivery = read_backlog(folder)
    heartbeat = snapshot.get('heartbeat_unix', 0)
    running = _matches(snapshot.get('process')) and not snapshot.get('stopped_at')
    stale = not running or time.time()-heartbeat > max(45, config['sample_seconds']*3)
    return {**snapshot, 'running': bool(running), 'stale': stale,
            'status': 'unknown' if stale else snapshot.get('status', 'unknown'),
            'notifications_configured': bool(private),
            'notifications': {**delivery, 'configured': bool(private), 'configuration_error': error},
            'incidents': delivery['incidents'], 'log': f'journalctl -u {UNIT}',
            'data_dir': str(folder)}
