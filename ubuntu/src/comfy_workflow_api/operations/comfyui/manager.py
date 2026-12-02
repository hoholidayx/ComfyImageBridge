"""Manage the ComfyUI instance launched by the configured script."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.parse import urlparse
import uuid

from ...backend import BackendUnavailable
from ...client import Client
from ...settings import load_settings, module_root, service_paths
from ...storage import now, read_json, write_json
from ..power import gate
from . import readiness
from .admission import management
from .readiness import (
    group, incarnation_exited, instance_id, known_members as _known_members, process_identity,
    process_matches, queue_ids, resume_evidence,
)
from .render_probe import run_probe


GRACEFUL_STOP_SECONDS = 120


def _busy(current, message='Generation is active; wait or cancel its task before normal stop/restart'):
    return {**current, 'ready':False, 'healthy':False, 'busy':True,
            'state':'busy', 'approval_required':False, 'host_awake':True,
            'message':message, 'next_action':'wait_or_cancel_task'}


class ComfyUIManager:
    queue_ids = staticmethod(queue_ids)

    def __init__(self, root, *, settings=None, client=None):
        self.root = module_root(root)
        settings = load_settings(self.root) if settings is None else settings
        self.settings = settings
        self.comfy_dir, self.run_script, self.uv_bin = service_paths(self.root, settings)
        self.data_root = Path(settings['data_dir'])
        self.data = self.data_root / 'comfyui-service'
        self.state_path = self.data / 'state.json'
        self.log = self.data / 'comfyui.log'
        target = urlparse(settings['base_url'])
        if target.scheme != 'http' or target.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('Service management requires a configured loopback http ComfyUI URL')
        self.port = target.port or 80
        self.client = client if client is not None else Client(settings['base_url'], timeout=2)

    def status(self):
        current = readiness.observe(self.data, self.client, self.port)
        current['sleep_cycle'] = gate.status(SimpleNamespace(data=self.data_root))
        try:
            from ..hardware.status import status as hardware_status
            current['hardware_health'] = hardware_status(self.root)
        except Exception as exc:
            current['hardware_health'] = {'status': 'unknown', 'error': str(exc)}
        return current

    @contextmanager
    def lock(self, name='control.lock'):
        self.data.mkdir(parents=True, exist_ok=True)
        with (self.data/name).open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def listeners(self):
        return readiness.listeners(self.port)

    def fingerprints(self):
        paths = {name: self.comfy_dir/name for name in ('pyproject.toml', 'uv.lock')}
        paths['run_script'] = self.run_script
        return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}

    @staticmethod
    def _collect_members(state):
        live = _known_members(state)
        root = state.get('process') or {}
        pgid = state.get('process_group', root.get('pid'))
        # Only expand an existing verified session while an owned anchor is alive.
        if live:
            for proc in Path('/proc').iterdir():
                if proc.name.isdigit() and group(int(proc.name)) == (pgid, pgid):
                    candidate = process_identity(int(proc.name))
                    if candidate and candidate['uid'] == os.getuid() and int(candidate.get('start_ticks', 0)) >= int(root.get('start_ticks', 0)):
                        live[candidate['pid']] = candidate
        return live

    @staticmethod
    def _signal_one(item, sig):
        if not process_matches(item):
            raise RuntimeError('Process identity changed immediately before signal')
        if hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'):
            fd = os.pidfd_open(item['pid'])
            try:
                if not process_matches(item):
                    raise RuntimeError('Process identity changed before pidfd signal')
                signal.pidfd_send_signal(fd, sig)
            finally:
                os.close(fd)
        else:
            os.kill(item['pid'], sig)

    def _snapshot_history(self, state, current):
        """Preserve already-finished SDK jobs before this in-memory history disappears."""
        state['active_prompt_ids'] = queue_ids(current)
        targets = set()
        for path in (self.data.parent/'runs').glob('*/task.json'):
            try:
                task = read_json(path)
                if task.get('service_instance_id') == instance_id(state) and task.get('prompt_id') and task.get('state') not in ('completed','failed','cancelled','interrupted_by_restart'):
                    targets.add(task['prompt_id'])
            except (OSError, ValueError):
                continue
        state['retirement_history_snapshot'] = {}
        state['history_snapshot_complete'] = not targets
        if not targets:
            return
        try:
            history = self.client.request('/history')
            state['retirement_history_snapshot'] = {key:value for key,value in history.items() if key in targets}
            state['history_snapshot_at'] = now()
            state['history_snapshot_complete'] = True
        except Exception as exc:
            state['history_snapshot_error'] = str(exc)

    def _retire(self, state):
        recorded = [state.get('process')] + state.get('managed_processes', [])
        if not all(incarnation_exited(item) for item in recorded):
            raise RuntimeError('Process incarnation is still present or unreadable; refusing retirement')
        ended = now()
        sid = instance_id(state)
        if sid:
            write_json(self.data/'retired-instances'/f'{sid}.json',
                       {**state, 'service_instance_id': sid, 'ended_at': ended, 'verified': True,
                        'exit_verified_at': ended, 'recorded_processes': recorded,
                        'history_snapshot': state.get('retirement_history_snapshot', {})})
        state.update(phase='stopped', stopped_at=ended, service_instance_id=sid, verification=None)
        write_json(self.state_path, state)

    @staticmethod
    def _signal_targets(members, current, sig, root_pid):
        """Signal the application once; a non-TTY uv parent forwards INT/TERM.

        Signalling both child and uv delivers two interrupts to Python and can
        interrupt its atexit cleanup. The wrapper exits naturally with its child.
        KILL is not forwarded and must cover every verified owned member.
        """
        if sig == signal.SIGKILL:
            return list(members.values())
        owners = {owner['pid'] for listener in current.get('listeners', [])
                  for owner in listener.get('owners', []) if owner.get('pid') in members}
        children = {pid for pid in members if pid != root_pid}
        targets = (owners & children) or owners or children or set(members)
        return [members[pid] for pid in sorted(targets)]

    def _wait_for_shutdown(self, state, seconds):
        deadline = time.monotonic()+max(0, seconds)
        while True:
            if not _known_members(state):
                self._retire(state)  # independently proves every recorded incarnation ended
                result = self.status()
                if result.get('listeners'):
                    result.update(blocked=True, port_conflict=True,
                                  message='Old instance ended; foreign listener prevents restart. No signal sent.')
                return result
            if time.monotonic() >= deadline:
                return None
            time.sleep(.2)

    def _stop(self, force=False):
        current = self.status()
        if not current['owned_process_running']:
            if current.get('process') and current.get('recorded_phase', current.get('phase')) in ('starting','running','stopping'):
                self._retire(read_json(self.state_path))
                result = self.status()
                if result.get('listeners'):
                    result.update(blocked=True, port_conflict=True, message='Old instance ended; foreign listener prevents restart. No signal sent.')
                return result
            if current.get('http_healthy') or current.get('listeners'):
                raise RuntimeError('No matching owned process; refusing to signal any PID')
            return current
        state = read_json(self.state_path)
        root = state.get('process') or {}
        pgid = state.get('process_group', root.get('pid'))
        if any(group(item['pid']) != (pgid, pgid) for item in _known_members(state).values()):
            raise RuntimeError('Session/process group mismatch; refusing to signal')
        if current['listeners'] and not current['owned_listener']:
            raise RuntimeError('Listener ownership mismatch; refusing to signal')
        shutdown = state.get('graceful_shutdown') or {}
        waiting = bool(state.get('phase') == 'stopping' and
                       shutdown.get('service_instance_id') == instance_id(state) and
                       (shutdown.get('queue_prompt_ids') == [] or shutdown.get('force_stop')))
        if not waiting and not force and queue_ids(current) != []:
            return _busy(current)
        state['service_instance_id'] = instance_id(state)
        original_jobs = shutdown.get('queue_prompt_ids') if waiting else queue_ids(current)
        steps = []
        if waiting:
            try:
                remaining = max(0, min(GRACEFUL_STOP_SECONDS, datetime.fromisoformat(shutdown['deadline_at']).timestamp()-time.time()))
            except (KeyError, TypeError, ValueError):
                remaining = 0
            ended = self._wait_for_shutdown(state, remaining)
            if ended is not None:
                return ended
        else:
            steps.append((signal.SIGINT, 10 if force else GRACEFUL_STOP_SECONDS))
        # User policy: owned-instance shutdown timeout escalates automatically.
        # There is no per-incident approval or model-provided permission flag.
        steps += [(signal.SIGTERM, 5), (signal.SIGKILL, 5)]
        for sig, seconds in steps:
            current = self.status()
            if not _known_members(state):
                self._retire(state)
                result = self.status()
                if result.get('listeners'):
                    result.update(blocked=True, port_conflict=True, message='Old instance ended; foreign listener prevents restart')
                return result
            if current['listeners'] and not current['owned_listener']:
                raise RuntimeError('Listener ownership changed; refusing further signals')
            actual = queue_ids(current)
            if not force and actual is not None and set(actual)-set(original_jobs or []):
                return _busy(current, 'New generation appeared during shutdown; no further signal sent')
            members = self._collect_members(state)
            if not members:
                self._retire(state)
                return self.status()
            if any(group(item['pid']) != (pgid, pgid) for item in members.values()):
                raise RuntimeError('Process group changed before signal')
            state['managed_processes'] = list(members.values())
            if sig == signal.SIGINT:
                self._snapshot_history(state, current)
            targets = self._signal_targets(members, current, sig, root.get('pid'))
            state['phase'] = 'stopping'
            if sig == signal.SIGINT:
                state['graceful_shutdown'] = {
                    'service_instance_id':state['service_instance_id'], 'started_at':now(),
                    'deadline_at':datetime.fromtimestamp(time.time()+seconds,timezone.utc).isoformat(),
                    'queue_prompt_ids':original_jobs, 'force_stop':force, 'signal_targets':targets}
            state.setdefault('signals', []).append({'at':now(), 'signal':sig.name,
                'pids':sorted(item['pid'] for item in targets), 'force_recovery':force,
                'policy':'automatic_owned_instance_timeout_escalation'})
            write_json(self.state_path,state)
            for item in sorted(targets,key=lambda item:item['pid']==root.get('pid')):
                if process_matches(item):
                    try:
                        self._signal_one(item,sig)
                    except ProcessLookupError:
                        pass
            ended = self._wait_for_shutdown(state,seconds)
            if ended is not None:
                return ended
        return {**self.status(), 'blocked':True, 'ready':False, 'healthy':False,
                'state':'blocked', 'approval_required':False,
                'message':'Owned process did not exit after SIGKILL; possible driver/kernel wait. No repeated restart or reboot.'}

    def _start(self, before_launch=None):
        current = self.status()
        if current.get('processes_exited') and self.state_path.exists():
            saved = read_json(self.state_path)
            if saved.get('phase') != 'stopped':
                self._retire(saved)
                current = self.status()
        if current['http_healthy']:
            if not current['owned_listener']:
                raise RuntimeError('HTTP service is not an owned listener; refusing adoption')
            saved = read_json(self.state_path)
            if not saved.get('service_instance_id') or not saved.get('process', {}).get('boot_id'):
                saved['service_instance_id'] = instance_id(saved)
                saved['process'] = process_identity(saved['process']['pid'])
                saved['managed_processes'] = list(self._collect_members(saved).values())
                write_json(self.state_path, saved)
                current = self.status()
            return {**current, 'reused_existing': True}
        if current['owned_process_running']:
            raise RuntimeError('Owned process is alive but HTTP-unhealthy; inspect or request recovery')
        if current['listeners']:
            raise RuntimeError(f'Port {self.port} has a LISTEN socket; refusing to launch or kill any process')
        before = self.fingerprints()
        for command in ([str(self.uv_bin),'lock','--check','--offline'], [str(self.uv_bin),'sync','--inexact','--dry-run','--locked','--offline']):
            result = subprocess.run(command, cwd=self.comfy_dir, text=True, capture_output=True, check=True, timeout=45)
            with (self.data/'preflight.log').open('a') as stream:
                stream.write(result.stdout+result.stderr)
            if 'Would make no changes' not in result.stderr+result.stdout and 'sync' in command:
                raise RuntimeError('uv preflight would change the environment; refusing to start')
        command = ['/usr/bin/nohup', str(self.run_script)]
        env = {**os.environ, 'PATH': str(self.uv_bin.parent)+':'+os.environ.get('PATH','')}
        started = time.monotonic()
        retries_started = None
        while True:
            offset = self.log.stat().st_size if self.log.exists() else 0
            if before_launch is not None:
                before_launch()
                if self.listeners():
                    raise BackendUnavailable(f'Port {self.port} acquired a listener before launch')
            with self.log.open('ab', buffering=0) as log:
                process = subprocess.Popen(command, cwd=self.comfy_dir, env=env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            original = process_identity(process.pid)
            if not original:
                raise RuntimeError('Launcher exited immediately; see '+str(self.log))
            state = {'phase':'starting', 'service_instance_id': str(uuid.uuid4()), 'started_at': now(),
                     'launch_resume_id': resume_evidence().get('resume_id'), 'process': original,
                     'managed_processes': [], 'process_group': process.pid, 'launch_command': command,
                     'cwd': str(self.comfy_dir), 'log': str(self.log), 'before_sha256': before}
            write_json(self.state_path, state)
            retry = False
            while time.monotonic()-started < 180:
                if process.poll() is not None:
                    state.update(phase='failed', exit_code=process.returncode)
                    write_json(self.state_path, state)
                    with self.log.open('rb') as stream:
                        stream.seek(offset)
                        tail = stream.read()[-12000:].lower()
                    address_in_use = b'address already in use' in tail or b'errno 98' in tail
                    if before_launch is None and address_in_use and not self.listeners():
                        retries_started = time.monotonic() if retries_started is None else retries_started
                        if time.monotonic()-retries_started < 15:
                            time.sleep(.5)
                            retry = True
                            break
                    raise RuntimeError('ComfyUI launcher exited; see '+str(self.log))
                live = process_identity(process.pid)
                if not live or any(live[k] != original[k] for k in ('pid','uid','start_ticks','boot_id')):
                    raise RuntimeError('Launcher identity changed; no signal sent')
                state['process'] = live  # exec may legitimately replace uv/nohup argv, never PID/start identity.
                state['managed_processes'] = list(self._collect_members(state).values())
                write_json(self.state_path, state)
                result = self.status()
                if result['http_healthy'] and result['owned_listener']:
                    after = self.fingerprints()
                    state.update(phase='running', ready_at=now(), startup_seconds=round(time.monotonic()-started,3),
                                 files_unchanged=before == after, after_sha256=after)
                    write_json(self.state_path, state)
                    if before != after:
                        raise RuntimeError('Original script changed protected project files; inspect state.json')
                    return self.status()
                time.sleep(.5)
            if not retry:
                raise TimeoutError('No healthy owned listener after 180 seconds; process retained, inspect log')

    def _smoke(self, cold=False):
        from . import thermal_monitor

        api = SimpleNamespace(root=self.root, settings=self.settings, data=self.data_root, client=self.client)
        return run_probe(root=self.root, data=self.data, comfy_dir=self.comfy_dir, client=self.client,
                         status=self.status, cold=cold,
                         protect=lambda task, prompt, instance: thermal_monitor.register(api, 'smoke', task, prompt, instance))

    def start_if_stopped(self, *, operation_id, expected_sleep_epoch, prepare, before_launch):
        """Demand startup may start an absent instance and verify only that launch."""
        with self.lock(), management(self.data_root, operation_id, expected_sleep_epoch):
            current = self.status()
            if current['ready']:
                return current
            if not readiness.confirmed_stopped(current):
                raise BackendUnavailable('Automatic startup requires a stopped instance and a free port')
            prepare(current)
            started = self._start(before_launch=before_launch)
            return started if started.get('reused_existing') else self._smoke(cold=True)

    def _ensure_ready(self):
        current = self.status()
        cold = not current['render_verified']
        if current.get('shutdown_pending'):
            stopped = self._stop()
            if stopped.get('busy') or stopped.get('blocked'):
                return stopped
            self._start()
            cold = True
        elif current['owned_process_running'] and current.get('crossed_resume'):
            if queue_ids(current) is None or queue_ids(current):
                return {**current, 'busy':True, 'ready':False, 'healthy':False,
                        'message':'Owned instance predates resume but queue is busy/unknown; no restart or smoke'}
            stopped = self._stop()
            if stopped.get('busy') or stopped.get('blocked'):
                return stopped
            self._start()
            cold = True
        else:
            self._start()
        current = self.status()
        if current['ready']:
            return {**current, 'reused_existing':True}
        if queue_ids(current):
            return {**current, 'busy':True, 'message':'Queue is busy; readiness not yet verified'}
        return self._smoke(cold=cold)

    def _recover(self):
        before = self.status()
        if before.get('ready') and queue_ids(before):
            return _busy(before, 'Healthy generation is active; wait or cancel the task before recovery')
        try:
            result = self._ensure_ready()
        except Exception as exc:
            current = self.status()
            if isinstance(exc, (ValueError, FileNotFoundError, subprocess.CalledProcessError)) or not current.get('owned_process_running') or current.get('listeners') and not current.get('owned_listener'):
                return {**current, 'blocked':True, 'ready':False, 'healthy':False, 'failure_kind':'configuration_or_ownership', 'message':str(exc)}
            result = {**current,'ready':False,'message':str(exc)}
        if result.get('ready') and 'smoke' not in result:
            if queue_ids(result) != []:
                return _busy(result)
            result = self._smoke(cold=False)
        if result.get('ready'):
            return result
        smoke = result.get('smoke', {})
        if smoke.get('error_code') in ('thermal_stop', 'thermal_cooldown'):
            return {**result, 'blocked': True, 'message': 'Thermal protection blocked render verification'}
        if smoke.get('failure_kind') == 'runtime_admission':
            return {**result, 'blocked': True, 'message': 'Runtime admission blocked render verification'}
        if smoke.get('failure_kind') == 'configuration':
            return {**result, 'blocked':True, 'message':'Smoke configuration rejected; fix workflow/nodes rather than restarting'}
        current = self.status()
        if current.get('service_instance_id') != before.get('service_instance_id'):
            return {**result, 'blocked':True, 'message':'One startup/restart was already attempted; no repeated recovery'}
        if not current.get('owned_process_running'):
            return {**result, 'blocked':True, 'message':'No owned live process remains; query status and use ensure_ready'}
        stopped = self._stop(force=True)
        if stopped.get('blocked'):
            return stopped
        self._start()
        result = self._smoke(cold=True)
        if not result.get('ready'):
            result.update(blocked=True, message='One automatic recovery attempt completed but rendering still fails; no repeated restart/reboot')
        return result

    def execute(self, action, operation_id=None, expected_sleep_epoch=gate.ANY_EPOCH, *, before_action=None, after_stop=None):
        if action == 'status':
            return self.status()
        if action not in ('start','stop','restart','ensure_ready','recover'):
            raise ValueError('Unsupported service action')
        operation_id = operation_id or str(uuid.uuid4())
        with self.lock(), management(self.data_root, operation_id, expected_sleep_epoch):
            if before_action is not None:
                before_action()
            if self.state_path.exists():
                state = read_json(self.state_path)
                state['operation_id'] = operation_id
                write_json(self.state_path,state)
            if action == 'start':
                return self._ensure_ready()
            if action == 'stop':
                stopped = self._stop()
                if after_stop is not None:
                    after_stop(stopped)
                return stopped
            if action == 'restart':
                result = self._stop()
                if result.get('busy') or result.get('blocked'):
                    return result
                self._start()
                return self._smoke(cold=True)
            if action == 'ensure_ready':
                return self._ensure_ready()
            return self._recover()


def main(root, argv=None):
    from ..environment_monitor import ComfyMonitor

    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start', 'stop', 'restart', 'status', 'ensure_ready', 'recover'])
    args = parser.parse_args(argv)
    manager = ComfyUIManager(root)
    try:
        print(json.dumps(ComfyMonitor(manager, operator=True).execute(args.action), ensure_ascii=False, indent=2))
    except Exception as exc:
        error = {'error': str(exc), 'log': str(manager.log)}
        if getattr(exc, 'code', None):
            error['error_code'] = exc.code
        print(json.dumps(error), file=sys.stderr)
        return 1
    return 0
