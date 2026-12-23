"""Sample hardware, persist observations and supervise the SMTP sender."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
import uuid

from ...settings import module_root
from ...storage import now, write_json
from ..process_identity import identity
from .config import configuration, smtp_configuration
from .events import EventStore, clean, queue_event
from .sender import Sender, deliver
from .status import UNIT, status


def check(root):
    from .probe import CpuSampler, gpu_probe
    config, _ = configuration(root)
    return {'observed_at': now(), 'cpu': CpuSampler().sample(),
            'gpu': gpu_probe(root, timeout_seconds=config['probe_timeout_seconds'])}


@contextmanager
def _singleton(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder/'daemon.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def run(root):
    from .probe import CpuSampler, gpu_probe, read_kernel_events
    root = Path(root).resolve()
    config, folder = configuration(root)
    stopping = threading.Event()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    with _singleton(folder):
        store = EventStore(root)
        sender = Sender(root)
        cpu_sampler = CpuSampler()
        process = identity(os.getpid())
        started = now()
        sender.start()
        snapshot = {}
        try:
            while not stopping.is_set():
                tick = time.monotonic()
                try:
                    cpu = cpu_sampler.sample()
                except Exception as exc:
                    cpu = {'status': 'unknown', 'error': type(exc).__name__}
                try:
                    gpu = gpu_probe(root, timeout_seconds=config['probe_timeout_seconds'])
                except Exception as exc:
                    gpu = {'status': 'unknown', 'observed_at': now(), 'error': type(exc).__name__, 'gpus': []}
                try:
                    kernel = read_kernel_events(cursor=store.state('kernel_cursor'), boot_id=store.state('kernel_boot_id'))
                except Exception as exc:
                    kernel = {'events': [], 'error': type(exc).__name__}
                incidents = store.observe(cpu, gpu, kernel)
                level = 'critical' if any(item['severity'] == 'critical' for item in incidents) else 'warning' if incidents else 'unknown' if gpu.get('status') != 'ok' else 'ok'
                snapshot = {'observed_at': now(), 'heartbeat_unix': time.time(), 'status': level,
                    'cpu': cpu, 'gpu': gpu, 'kernel_error': kernel.get('error'), 'incidents': incidents,
                    'process': process, 'started_at': started, 'command': [sys.executable, *sys.argv],
                    'unit': UNIT, 'invocation_id': os.environ.get('INVOCATION_ID'), 'sighup': 'ignored',
                    'log': f'journalctl -u {UNIT}'}
                write_json(folder/'health.json', snapshot)
                stopping.wait(max(0, config['sample_seconds']-(time.monotonic()-tick)))
        finally:
            sender.stop()
            store.close()
            if snapshot:
                write_json(folder/'health.json', {**snapshot, 'stopped_at': now()})
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root')
    parser.add_argument('action', choices=('run', 'status', 'check', 'test-email', '_send'))
    parser.add_argument('--event-id')
    args = parser.parse_args()
    root = module_root(args.root)
    try:
        if args.action == 'run':
            return run(root)
        if args.action == '_send':
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            def expired(*_):
                raise TimeoutError('SMTP total deadline exceeded')
            signal.signal(signal.SIGALRM, expired)
            signal.alarm(15)
            return deliver(root, str(uuid.UUID(args.event_id)))
        if args.action == 'status':
            result = status(root)
        elif args.action == 'check':
            result = check(root)
        else:
            event_id = queue_event(root, 'test', {'message': 'Hardware-monitor SMTP test notification'})
            result = {'queued': True, 'event_id': event_id, 'notifications_configured': bool(smtp_configuration(root)[0]),
                      'message': 'The running monitor sends this event asynchronously; status reports delivery or configuration errors'}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({'success': False, 'error': clean(str(exc)), 'type': type(exc).__name__}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
