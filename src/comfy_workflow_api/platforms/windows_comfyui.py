"""Reuse or start the configured Windows portable ComfyUI on generation demand."""
from http.client import HTTPException
import logging
import os
from pathlib import Path
import socket
import subprocess
import time
from urllib.parse import urlsplit

from ..backend import BackendUnavailable
from ..client import APIError
from ..storage import now, read_json, write_json
from .windows_process import listener_process, portable_server_running, process_info, startup_mutex, system_exe


LOG = logging.getLogger(__name__)


def local_url(value):
    url = urlsplit(value)
    if (url.scheme != 'http' or url.hostname not in ('localhost', '127.0.0.1') or url.username is not None
            or url.query or url.fragment or url.port == 0):
        raise ValueError('Windows requires a local IPv4 ComfyUI HTTP endpoint')
    # Attribute API responses and TCP ownership to the same address even for localhost.
    return url._replace(netloc=f'127.0.0.1:{url.port or 80}').geturl().rstrip('/')


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError('ComfyUI startup deadline expired')
    return seconds


def check_port_free(port):
    # Includes conflicts not visible as a TCP4 listener, e.g. a reserved Windows port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind(('127.0.0.1', port))


class ApiNotReady(BackendUnavailable):
    """There is a listener, so a failed HTTP probe never authorizes a launch."""


class WindowsComfyUI:
    def __init__(self, backend):
        self.client = backend.client
        self.client.base_url = local_url(self.client.base_url)
        self.port = urlsplit(self.client.base_url).port
        self.auto = backend.settings['environment_monitor']['auto_start']
        self.service = backend.settings.get('service', {})
        self.timeout = self.service.get('startup_timeout_seconds', 180)
        if type(self.timeout) is not int or self.timeout < 1:
            raise ValueError('service.startup_timeout_seconds must be a positive integer')
        self.retry_delay = max(self.timeout, backend.settings['wait_timeout'])
        self.home = backend.data / 'windows-comfyui'
        self.log = self.home / 'startup.log'
        self.state = self.home / 'startup.json'
        self.last_error = None
        self.last_ready = None
        if self.auto:
            if self.client.base_url != local_url(backend.settings['base_url']):
                raise ValueError('Windows ComfyUI autostart requires the configured base_url')
            directory = Path(self.service.get('comfy_dir', ''))
            if not directory.is_absolute():
                raise ValueError('Windows ComfyUI autostart requires an absolute service.comfy_dir')
            self.comfy = directory.resolve()
            python = self.service.get('windows_python')
            if python is not None and (not isinstance(python, str) or not Path(python).is_absolute()):
                raise ValueError('service.windows_python must name an absolute Windows Python executable')
            self.python = (Path(python) if python else self.comfy.parent / 'python_embeded' / 'python.exe').resolve()

    def _probe(self, deadline):
        owner = listener_process(self.port)
        if owner is None:
            return None
        if self.auto and owner.image.resolve() != self.python:
            raise BackendUnavailable(f'Port {self.port} belongs to PID {owner.pid} outside the configured portable Python')
        try:
            def get(path):
                return self.client.request(path, timeout=min(3, remaining(deadline)), max_bytes=1024 * 1024)

            stats = get('/system_stats')
            if not isinstance(stats['system']['comfyui_version'], str) or not stats['system']['comfyui_version']:
                raise ValueError('missing ComfyUI version')
            # GET /prompt reports queue readiness without reading users' queued graphs.
            count = get('/prompt')['exec_info']['queue_remaining']
            if type(count) is not int or count < 0:
                raise ValueError('invalid ComfyUI queue counter')
        except (HTTPException, OSError, APIError, ValueError, KeyError, TypeError) as exc:
            detail = f'HTTP {exc.status}' if isinstance(exc, APIError) else type(exc).__name__
            raise ApiNotReady(f'PID {owner.pid} on port {self.port} has no ready ComfyUI API ({detail})') from exc
        if listener_process(self.port) != owner:
            raise ApiNotReady(f'ComfyUI listener on port {self.port} changed during the API probe')
        return owner.identity

    def _command(self):
        script = self.service.get('run_script')
        args = self.service.get('windows_args')
        if script is not None and not isinstance(script, str):
            raise ValueError('service.run_script must be a Windows launcher path')
        if not self.python.is_file() or not (self.comfy / 'main.py').is_file():
            raise ValueError('Configured Windows Python executable or ComfyUI/main.py is missing')
        if script and args is not None:
            raise ValueError('Configure only the original run_script or the portable windows_args')
        if script:
            path = Path(script)
            if not path.is_absolute() or not path.is_file():
                raise ValueError('service.run_script must name an existing absolute Windows launcher')
            if path.suffix.lower() == '.ps1':
                return [str(system_exe('WindowsPowerShell/v1.0/powershell.exe')), '-NoProfile',
                        '-NonInteractive', '-File', str(path)], path.parent
            if path.suffix.lower() in ('.cmd', '.bat') and not any(c in str(path) for c in '"%\r\n'):
                cmd = subprocess.list2cmdline([str(system_exe('cmd.exe'))])
                return f'{cmd} /d /v:off /s /c ""{path}""', path.parent
            raise ValueError('Unsupported Windows ComfyUI launcher path (use .cmd, .bat or .ps1)')
        if not isinstance(args, list) or not args or not all(isinstance(a, str) and a and '\0' not in a for a in args):
            raise ValueError('Set service.run_script or copy the verified portable Python argv to service.windows_args')
        # Preserve the actual python switches, main.py, model paths and GPU settings verbatim.
        main = next((i for i, arg in enumerate(args) if not arg.startswith('-')), None)
        if main is None or (self.comfy.parent / args[main]).resolve() != self.comfy / 'main.py':
            raise ValueError('service.windows_args must invoke the configured ComfyUI/main.py')
        if '-c' in args[:main] or '-m' in args[:main]:
            raise ValueError('service.windows_args must run main.py directly')
        ports = []
        for i in range(main + 1, len(args)):
            arg = args[i]
            if arg == '--port':
                ports.append(args[i + 1] if i + 1 < len(args) else '')
            elif arg.startswith('--port='):
                ports.append(arg.partition('=')[2])
        if (ports or ['8188']) != [str(self.port)]:
            raise ValueError('ComfyUI --port in service.windows_args must match base_url')
        return [str(self.python), *args], self.comfy.parent

    def _wait(self, deadline, process=None, expected=None):
        detail = f'no listener on port {self.port}'
        while time.monotonic() < deadline:
            try:
                identity = self._probe(deadline)
            except ApiNotReady as exc:
                detail = str(exc)
            else:
                if identity is not None:
                    if expected is not None and identity != expected:
                        raise BackendUnavailable(f'Port {self.port} belongs to a different ComfyUI instance')
                    return identity
            if process is not None:
                code = process.poll()
                # A successful host script can hand off to the portable interpreter.
                if code is not None and (code or expected is not None):
                    raise BackendUnavailable(f'ComfyUI launcher exited with code {code} before API readiness')
            time.sleep(min(.25, max(0, deadline - time.monotonic())))
        raise BackendUnavailable(f'Timed out waiting for ComfyUI: {detail}')

    def _previous_attempt(self):
        try:
            prior = read_json(self.state)
        except FileNotFoundError:
            return {}
        if (not isinstance(prior, dict) or prior.get('phase') not in ('starting', 'failed', 'ready', 'idle_stopped')
                or type(prior.get('retry_after')) not in (int, float)):
            raise ValueError(f'Invalid ComfyUI startup record: {self.state}')
        pid = prior.get('pid')
        if pid is not None and (type(pid) is not int or not 0 < pid <= 0xffffffff):
            raise ValueError(f'Invalid launcher PID in {self.state}')
        return prior

    def _under_lock(self, deadline):
        try:
            instance = self._probe(deadline)
        except ApiNotReady:
            return self._wait(deadline)
        if instance:
            return instance
        prior = self._previous_attempt()
        command, cwd = self._command()
        recent = prior.get('command') == command and time.time() < prior.get('retry_after', 0)
        if recent and prior['phase'] == 'failed':
            raise BackendUnavailable(prior.get('error') or 'Previous ComfyUI launch failed')
        if prior.get('pid') and prior['phase'] != 'idle_stopped':
            previous = process_info(prior['pid'])
            if previous and previous.identity == prior.get('launcher_instance'):
                return self._wait(deadline)
        if recent and prior['phase'] == 'starting':
            return self._wait(deadline)  # The script may have handed off before Bridge exited.
        if portable_server_running(self.python, min(10, remaining(deadline))):
            # A manual start may still be importing, or may be serving a different port.
            return self._wait(deadline)
        try:
            check_port_free(self.port)
        except OSError:
            # A manual start can finish while CIM is inspecting the portable interpreter.
            try:
                instance = self._probe(deadline)
            except ApiNotReady:
                return self._wait(deadline)
            if instance:
                return instance
            raise
        remaining(deadline)
        record = {'phase': 'starting', 'started_at': now(), 'port': self.port, 'command': command,
                  'cwd': str(cwd), 'log': str(self.log), 'retry_after': time.time() + self.retry_delay}
        with self.log.open('ab', buffering=0) as output:
            # Record intent before CreateProcess, including when Bridge exits in that window.
            write_json(self.state, record)
            try:
                output.write(f'\n[{record["started_at"]}] Starting ComfyUI for port {self.port}\n'.encode())
                env = {k: v for k, v in os.environ.items() if k.upper() not in ('PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV')}
                # Script shells need a hidden console to pass redirected handles to their child.
                direct = self.service.get('windows_args') is not None
                console_flags = subprocess.DETACHED_PROCESS
                if not direct and os.name == 'nt':
                    console_flags = subprocess.CREATE_NO_WINDOW
                process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                           stderr=subprocess.STDOUT, close_fds=True, creationflags=(
                                               console_flags | subprocess.CREATE_NEW_PROCESS_GROUP))
                record['pid'] = process.pid
                info = process_info(process.pid)
                record['launcher_instance'] = info.identity if info else None
                write_json(self.state, record)
                if direct and not info:
                    raise BackendUnavailable(f'Portable Python exited before API readiness (code {process.poll()})')
                instance = self._wait(deadline, process, info.identity if direct else None)
            except (BackendUnavailable, OSError, ValueError) as exc:
                record.update(phase='failed', error=str(exc))
                write_json(self.state, record)
                output.write(f'[{now()}] {exc}\n'.encode('utf-8', errors='replace'))
                raise
        record.update(phase='ready', listener_instance=instance, ready_at=now())
        write_json(self.state, record)
        LOG.info('Windows ComfyUI ready on port %s, instance %s', self.port, instance)
        return instance

    def _ensure(self):
        deadline = time.monotonic() + (self.timeout if self.auto else 3)
        try:
            instance = self._probe(deadline)
        except ApiNotReady:
            if not self.auto:
                raise
            return self._wait(deadline)
        if instance:
            return instance
        if not self.auto:
            raise BackendUnavailable(f'ComfyUI is offline on port {self.port} and automatic startup is disabled')
        self.home.mkdir(parents=True, exist_ok=True)
        with startup_mutex(self.python, remaining(deadline)):
            return self._under_lock(deadline)

    def _record_recovery(self, instance):
        """A verified late/manual recovery ends the previous outage's retry suppression."""
        if not self.auto or instance == self.last_ready:
            return
        try:
            if self.state.is_file():
                with startup_mutex(self.python, 0):  # Never delay a healthy caller behind startup.
                    record = self._previous_attempt()
                    if record.get('port') == self.port and record.get('phase') in ('starting', 'failed'):
                        owner = listener_process(self.port)
                        if owner and owner.identity == instance:
                            record.pop('error', None)
                            record.update(phase='ready', ready_at=now(), listener_instance=instance)
                            write_json(self.state, record)
        except (OSError, ValueError):
            return  # The API is healthy even when diagnostic state is inaccessible.
        self.last_ready = instance

    def ensure(self):
        try:
            instance = self._ensure()
        except (BackendUnavailable, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self.last_ready = None
            message = f'ComfyUI port {self.port}: {exc}'
            if self.auto:
                message += f' (startup log: {self.log})'
            if message != self.last_error:
                LOG.warning('%s', message)
                self.last_error = message
            raise BackendUnavailable(message) from exc
        self.last_error = None
        self._record_recovery(instance)
        return instance
