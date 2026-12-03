"""Manage the detached queue worker shared by the HTTP and stdio frontends."""
import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

from .control import NOHUP, STOP_SECONDS, WORKER_START_SECONDS, control_lock, detached, ignores_hangup, reap_on_exit
from ..process_identity import identity
from ...settings import config_path, load_settings
from ...storage import now, read_json, write_json
from ...version import VERSION


def lock_owner(path):
    """Read the kernel's flock owner without briefly taking the worker lock."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    major, minor = os.major(info.st_dev), os.minor(info.st_dev)
    with Path('/proc/locks').open() as locks:
        for line in locks:
            fields = line.split()
            if fields[1:4] == ['FLOCK', 'ADVISORY', 'WRITE']:
                device_major, device_minor, inode = fields[5].split(':')
                if (int(inode) == info.st_ino and int(device_major, 16) == major
                        and int(device_minor, 16) == minor):
                    return int(fields[4])
    return None


class WorkerControl:
    def __init__(self, root, settings=None):
        self.root = Path(root).resolve()
        settings = load_settings(self.root) if settings is None else settings
        self.config = config_path(self.root)
        self.data = Path(settings['data_dir'])
        self.directory = self.data/'bridge-worker'
        self.state_file = self.directory/'state.json'
        self.log = self.directory/'worker.log'
        self.lock_file = self.data/'image-jobs/worker.lock'
        self.command = [str(self.root/'.venv/bin/python'), '-m', 'comfy_workflow_api.gateway.worker',
                        '--root', str(self.root), '--config', str(self.config)]
        # The listener and synchronous HTTP route settings belong to the frontend.
        worker_settings = {key: value for key, value in settings.items() if key not in ('mcp', 'openai_images', 'tts')}
        # A broken/changed optional speech config must not take healthy GPU protocols offline.
        raw_tts = json.dumps(settings.get('tts'), sort_keys=True, default=str).encode()
        self.tts_hash = hashlib.sha256(raw_tts).hexdigest()
        self.tts_available = False
        self.config_hash = hashlib.sha256(json.dumps(worker_settings, sort_keys=True, default=str).encode()).hexdigest()

    def record(self, phase):
        """Called only by the lock holder, including after recovery completes."""
        process = identity(os.getpid())
        if not process or process['command'] != self.command:
            raise RuntimeError('Queue worker must be launched by its deployment manager')
        write_json(self.state_file, {'phase': phase, 'process': process, 'version': VERSION,
                                     'config_hash': self.config_hash, 'updated_at': now(),
                                     'tts_hash': self.tts_hash if self.tts_available else None,
                                     'launch_command': [NOHUP, *self.command], 'log': str(self.log)})

    def status(self):
        owner = lock_owner(self.lock_file)
        try:
            saved = read_json(self.state_file)
        except FileNotFoundError:
            saved = {}
        except ValueError:
            if owner is not None:
                raise
            saved = {}
        if not isinstance(saved, dict):
            raise ValueError('Invalid queue worker process record')
        process = saved.get('process')
        owned = bool(owner and isinstance(process, dict) and owner == process.get('pid')
                     and process.get('uid') == os.getuid() and process.get('command') == self.command
                     and identity(owner) == process and detached(owner))
        ignores = bool(owned and ignores_hangup(owner))
        if owner is None:
            state = 'stopped'
        elif not owned:
            state = 'lock_conflict'
        elif saved.get('version') != VERSION:
            state = 'version_conflict'
        elif saved.get('config_hash') != self.config_hash:
            state = 'deployment_mismatch'
        elif not ignores:
            state = 'unhealthy'
        else:
            state = saved.get('phase')
            if state not in ('starting', 'running', 'stopping'):
                state = 'unhealthy'
        return {'state': state, 'healthy': state == 'running', 'owned_process': owned,
                'lock_owner': owner, 'process': process, 'version': saved.get('version'),
                'ignores_sighup': ignores, 'log': str(self.log)}

    def ready(self):
        try:
            return self.status()['healthy']
        except (OSError, ValueError):
            return False

    def tts_ready(self):
        try:
            return self.ready() and read_json(self.state_file).get('tts_hash') == self.tts_hash
        except (OSError, ValueError):
            return False

    def _start(self):
        current = self.status()
        if current['healthy']:
            return current
        launcher = None
        if current['state'] == 'stopped':
            with self.log.open('ab', buffering=0) as log:
                launcher = subprocess.Popen([NOHUP, *self.command], cwd=self.root, stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            reap_on_exit(launcher)
        elif current['state'] != 'starting':
            raise RuntimeError(f"Queue worker startup blocked ({current['state']}); see {self.log}")
        deadline = time.monotonic() + WORKER_START_SECONDS
        while time.monotonic() < deadline:
            current = self.status()
            if current['healthy']:
                return current
            if launcher is not None and launcher.poll() is not None:
                raise RuntimeError(f'Queue worker exited ({launcher.returncode}); see {self.log}')
            time.sleep(.1)
        raise RuntimeError(f'Queue worker did not confirm identity, lock and readiness; see {self.log}')

    def _stop(self):
        current = self.status()
        if current['state'] == 'stopped':
            return current
        if not current['owned_process'] or current['state'] == 'version_conflict':
            raise RuntimeError('Queue worker lock ownership is unverified')
        pid = current['lock_owner']
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return self.status()
        try:
            checked = self.status()
            if (not checked['owned_process'] or checked['state'] == 'version_conflict'
                    or checked['process'] != current['process']):
                raise RuntimeError('Queue worker identity or lock changed before signalling')
            try:
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            except ProcessLookupError:
                pass
            else:
                # A long-running dispatch may take time to finish. Stop admitting
                # new work as soon as the verified process has been asked to drain.
                saved = read_json(self.state_file)
                if saved.get('process') == current['process']:
                    write_json(self.state_file, dict(saved, phase='stopping', updated_at=now()))
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            if not poll.poll(STOP_SECONDS * 1000):
                raise RuntimeError(f'Queue worker did not stop before timeout; see {self.log}')
        finally:
            os.close(fd)
        return self.status()

    def run(self, action):
        if sys.platform != 'linux' or not hasattr(signal, 'pidfd_send_signal') or not hasattr(os, 'pidfd_open'):
            raise RuntimeError('Queue worker management requires Ubuntu with Linux pidfd support')
        if action == 'status':
            return self.status()
        with control_lock(self.directory):
            if action in ('stop', 'restart'):
                stopped = self._stop()
                if action == 'stop':
                    return stopped
            return self._start()

    def connect(self):
        # Stored results and tool discovery remain available during worker outages.
        try:
            self.run('start')
        except (OSError, ValueError, RuntimeError) as exc:
            logging.getLogger(__name__).error('Queue worker unavailable: %s', exc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('action', nargs='?', default='status', choices=('start', 'stop', 'restart', 'status'))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        control = WorkerControl(args.root)
        result = control.run(args.action)
        if args.action == 'status':
            from ..environment_monitor import environment_status
            result['environment'] = environment_status(control.data)
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0 if result['state'] == ('stopped' if args.action == 'stop' else 'running') else 1


if __name__ == '__main__':
    raise SystemExit(main())
