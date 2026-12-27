"""Release only the Windows worker's own idle ComfyUI. Never wake a backend to inspect it."""
from contextlib import contextmanager
from http.client import HTTPException
import logging
import sqlite3
import subprocess
import threading
import time

from ..client import APIError
from ..queue_demand import gpu_queues_busy
from ..storage import now, write_json
from .windows_process import launched_server, listener_process, process_info, startup_mutex, stop_listener

LOG = logging.getLogger('uvicorn.error.windows_idle')


class WindowsIdle:
    def __init__(self, comfy, data):
        self.comfy = comfy
        self.data = data
        self.seconds = comfy.service.get('idle_stop_seconds', 3600)
        if type(self.seconds) is not int or self.seconds < 0:
            raise ValueError('service.idle_stop_seconds must be a non-negative integer')
        self.lock = threading.Lock()
        self.active = 0
        self.sample = None
        self.since = 0
        self.next_check = 0
        self.last_error = None

    @contextmanager
    def activity(self):
        # Cover work before a durable row exists and reset even for very short jobs.
        with self.lock:
            self.active += 1
            self.sample = None
        try:
            yield
        finally:
            with self.lock:
                self.active -= 1

    def _owner(self, record):
        c = self.comfy
        if (record.get('phase') != 'ready' or record.get('port') != c.port
                or not record.get('launcher_instance')):
            return None
        owner = listener_process(c.port)
        if owner and owner.identity == record.get('listener_instance') and owner.image.resolve() == c.python:
            return owner

    def _get(self, path):
        return self.comfy.client.request(path, timeout=2, max_bytes=4 * 1024 * 1024)

    def _history(self):
        # A UI job can start and finish between polls. Retain only its ID in memory.
        history = self._get('/history?max_items=1')
        if not isinstance(history, dict) or len(history) > 1:
            raise ValueError('Unexpected ComfyUI history')
        return tuple(history)

    def _sample(self, native):
        owner = self._owner(self.comfy._previous_attempt())
        if not owner:
            return None
        with gpu_queues_busy(self.data, native=native) as busy:
            if busy:
                return None
        count = self._get('/prompt')['exec_info']['queue_remaining']
        if type(count) is not int or count != 0:
            return None
        return owner, self._history()

    def _stop(self, sample, native):
        c = self.comfy
        owner, history = sample
        with startup_mutex(c.python, 0):
            record = c._previous_attempt()
            if self._owner(record) != owner:
                return
            command, cwd = c._command()
            launcher = process_info(record['pid'])
            if (record['command'] != command or record['cwd'] != str(cwd) or not launcher
                    or launcher.identity != record['launcher_instance'] or not launched_server(owner, launcher)):
                raise OSError('Cannot confirm Bridge launch command or process ancestry')
            if self._history() != history:
                return
            with self.lock:
                if self.active or self.sample != sample:
                    return
                with gpu_queues_busy(self.data, native=native, reserve=True) as busy:
                    if busy:
                        return
                    queue = self._get('/queue')
                    if queue['queue_running'] != [] or queue['queue_pending'] != []:
                        return
                    stop_listener(owner, c.port)
            record.update(phase='idle_stopped', idle_stopped_at=now())
            write_json(c.state, record)
            LOG.info('Stopped idle ComfyUI %s after %s seconds', owner.identity, self.seconds)

    def poll(self, *, native):
        if not self.comfy.auto or not self.seconds or time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + min(15, self.seconds)
        try:
            with self.lock:
                if self.active:
                    return
                previous = self.sample
            sample = self._sample(native)
            with self.lock:
                if self.active or previous != self.sample:
                    return
                if sample is None or sample != previous:
                    self.sample = sample
                    self.since = time.monotonic()
                    return
                if time.monotonic() - self.since < self.seconds:
                    return
            self._stop(sample, native)
            self.sample = None
            self.last_error = None
        except (HTTPException, APIError, OSError, sqlite3.Error, subprocess.SubprocessError,
                ValueError, KeyError, TypeError) as exc:
            self.sample = None
            # Never write ComfyUI response bodies or prompt contents to the log.
            reason = type(exc).__name__ if isinstance(exc, APIError) else str(exc)
            if reason != self.last_error:
                LOG.warning('ComfyUI idle shutdown skipped: %s', reason)
                self.last_error = reason
