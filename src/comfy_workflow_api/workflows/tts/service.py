"""Single CPU executor attached to the detached Bridge worker, never the Comfy GPU scheduler."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
from threading import Thread
import time

from ...backend import BackendUnavailable
from ...operations.power import gate, guard
from ...storage import is_job_id
from .audio import audio_metadata
from .config import CPU_PROFILE, MAX_SEED, Config
from .executor import BreezeCPU, RenderError
from .store import Store, TTSError


# These are adapter boundaries, NOT runnable profiles. A future GPU implementation goes
# through native_queue/Comfy dispatch (including admission/thermal policy), not BreezeCPU.
RESERVED_PROFILES = {'cpu-comfy', 'gpu-comfy'}
VOICE_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
LOG = logging.getLogger(__name__)
_TMPFS = Path('/dev/shm')


def _valid_id(task):
    if not is_job_id(task):
        raise TTSError('invalid_request', 'Use a canonical UUID for the request or task ID')
    return task


def _public(row):
    def stamp(key):
        return datetime.fromtimestamp(row[key], timezone.utc).isoformat() if row[key] is not None else None

    result = {'task_id': row['task_id'], 'state': row['state'], 'seed': row['seed'], 'profile': row['profile'],
              'lane': 'cpu', 'voice_id_requested': row['voice'], 'voice_id_applied': None,
              'voice_selection_supported': False, 'created_at': stamp('created'),
              'started_at': stamp('started'), 'finished_at': stamp('ended')}
    if row['voice'] is not None:
        result['voice_notice'] = 'Voice selection is not implemented; the model default voice is used.'
    if row['error_code']:
        result['error_code'] = row['error_code']
    return result


class Unavailable:
    def __init__(self, code):
        self.code = code

    def fail(self):
        raise TTSError(self.code, 'The speech lane is unavailable. Existing image and video lanes are independent.')


def create_lane(api):
    """Misconfiguration or storage failure disables only this optional capability."""
    try:
        config = Config.parse(api.settings.get('tts'), api.root)
    except (ValueError, TypeError, OSError):
        LOG.warning('TTS configuration invalid; CPU speech is unavailable')
        return Unavailable('tts_misconfigured')
    if config is None:
        return None
    try:
        return TTSJobs(api, config)
    except (OSError, sqlite3.Error):
        LOG.error('TTS storage unavailable; image/video lanes remain active')
        return Unavailable('tts_storage_unavailable')


def quiesce_unavailable(data):
    """The exclusive worker may retire jobs when rolling back or disabling TTS."""
    home = data / 'tts-jobs'
    try:
        if (home / 'jobs.sqlite3').is_file():
            Store(home).recover(disabled=True)
            _clean_all_scratch(home)
    except (OSError, sqlite3.Error):
        # Preserve a pending-work marker if we cannot prove that no jobs remain.
        LOG.error('Unable to reconcile disabled TTS storage; inspect CPU lane before idle sleep')


def _clean_scratch(home):
    # Only private, Bridge-owned, canonical job directories. Never traverse symlinks.
    for path in home.glob('run-*'):
        if is_job_id(path.name[4:]) and not path.is_symlink() and path.is_dir():
            shutil.rmtree(path)


def _is_tmpfs(path):
    # Only the exact operator-selected standard mount, not a directory on the
    # root disk that happens to be named /dev/shm. This is an Ubuntu option.
    with Path('/proc/self/mountinfo').open() as mounts:
        for line in mounts:
            before, after = line.split(' - ', 1)
            if before.split()[4] == str(path) and after.split()[0] == 'tmpfs':
                return True
    return False


def _volatile_scratch(home, *, create=False):
    # Unique to this private data directory and stable across worker restarts.
    # /dev/shm is a sticky system directory on Ubuntu; never use an alien entry
    # or let an invalid entry redirect cleanup through a symlink.
    digest = hashlib.sha256(os.fsencode(home.resolve())).hexdigest()[:20]
    path = _TMPFS / f'comfybridge-tts-{os.geteuid()}-{digest}'
    if create:
        if not _is_tmpfs(_TMPFS):
            raise OSError('TTS temporary directory is not on tmpfs')
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if create:
            raise
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        if create:
            raise OSError('TTS temporary directory is not private')
        return None
    return path


def _clean_all_scratch(home):
    _clean_scratch(home)
    volatile = _volatile_scratch(home)
    if volatile is not None:
        _clean_scratch(volatile)


class TTSJobs:
    def __init__(self, api, config):
        self.api = api
        self.config = config
        self.store = Store(api.data / 'tts-jobs')
        self.scratch_home = (_volatile_scratch(self.store.home, create=True)
                             if config.scratch_on_tmpfs else self.store.home)
        self.executor = BreezeCPU(config)
        # Partition samples when the deployed model changes. No path or text is retained.
        try:
            model = config.model_path.stat()
            self.model_group = (config.threads, model.st_size, model.st_mtime_ns)
        except OSError:
            self.model_group = (config.threads,)

    def _reply(self, row, fingerprint):
        if fingerprint != row['fingerprint']:
            raise TTSError('request_conflict', 'This request ID was already used with different speech arguments')
        return _public(self._fresh(row))

    def _fresh(self, row):
        if (row['state'] in ('completed', 'failed') and row['ended'] is not None
                and row['ended'] + self.config.retention_seconds <= time.time()):
            self.store.prune(self.config.retention_seconds, self.config.max_results)
            return self.store.find(row['task_id'])
        return row

    def submit(self, request_id, text, instruct=None, seed=None, profile=CPU_PROFILE, voice_id=None, *, ready):
        task = _valid_id(request_id)
        if (not isinstance(text, str) or not text.strip() or '\0' in text
                or (instruct is not None and (not isinstance(instruct, str) or '\0' in instruct))
                or (seed is not None and (type(seed) is not int or not 0 <= seed <= MAX_SEED))
                or (voice_id is not None and (not isinstance(voice_id, str) or not re.fullmatch(VOICE_PATTERN, voice_id)))):
            raise TTSError('invalid_request', 'Invalid speech arguments')
        try:
            text.encode('utf-8')
            (instruct or '').encode('utf-8')
        except UnicodeEncodeError:
            raise TTSError('invalid_request', 'Dialogue and directions must be valid UTF-8 text') from None
        # No normalizing/rewriting the dialogue or blending the director note into it.
        encoded = json.dumps([text, instruct, seed, profile, voice_id], separators=(',', ':'),
                             ensure_ascii=True).encode('ascii')
        fingerprint = hashlib.sha256(encoded).hexdigest()
        row = self.store.find(task)
        if row is not None:
            return self._reply(row, fingerprint)
        if profile in RESERVED_PROFILES:
            raise TTSError('profile_disabled', 'The requested Comfy speech profile is reserved and not enabled')
        if profile != CPU_PROFILE:
            raise TTSError('profile_not_found', 'Unknown speech profile')
        if len(text) > self.config.max_text_chars or len(instruct or '') > self.config.max_instruct_chars:
            raise TTSError('invalid_request', 'Speech text or direction exceeds the configured character limit')
        if not ready():
            raise TTSError('worker_unavailable', 'No CPU speech worker is ready for this configuration')
        epoch = gate.admission_epoch(self.api)
        try:
            # The sleep gate is the common host-power fence, NOT the Comfy submission/GPU lock.
            # Hold while accepting; the durable pending marker takes over before this lease ends.
            with guard.hold(self.api, task_id=task, purpose='tts_cpu_enqueue', expected_sleep_epoch=epoch):
                with gate.admission_lock(self.api):
                    gate.assert_allowed(self.api, epoch)
                    row = self.store.accept(task, fingerprint, seed if seed is not None else secrets.randbelow(MAX_SEED + 1),
                                            profile, voice_id, text, instruct, self.config.max_pending, ready,
                                            model_group=self.model_group)
        except BackendUnavailable as exc:
            row = self.store.find(task)
            if row is None:
                raise TTSError('sleep_unavailable', 'The host sleep gate is not accepting CPU work') from exc
        return self._reply(row, fingerprint)

    def status(self, task):
        row, detail = self.store.status(_valid_id(task), self.config.retention_seconds)
        return {**_public(row), 'status_detail': detail}

    def result(self, task):
        row = self.store.result(_valid_id(task))
        if row is None:
            raise TTSError('task_not_found', 'Speech task not found')
        row = self._fresh(row)
        if row['state'] == 'expired':
            raise TTSError('result_expired', 'The speech result has expired')
        if row['state'] == 'failed':
            raise TTSError(row['error_code'] or 'tts_failed', 'The speech task failed; no WAV is available')
        if row['state'] != 'completed':
            raise TTSError('result_not_ready', 'No WAV is available in this task state')
        try:
            metrics = audio_metadata(row['wav'])
            if metrics != json.loads(row['metadata']):
                raise ValueError('Receipt mismatch')
        except (TypeError, ValueError):
            self.store.invalidate(task)
            raise TTSError('output_invalid', 'Stored WAV does not match its receipt') from None
        return {**_public(row), **metrics, 'mime_type': 'audio/wav'}, row['wav']

    def _run_one(self, request, stop):
        task = request['task_id']
        if not is_job_id(task):
            self.store.finish(task, code='invalid_task_record')
            return
        scratch = self.scratch_home / ('run-' + task)
        created = False
        try:
            scratch.mkdir(mode=0o700)
            created = True
            # Recovery also needs the idle inhibitor. No readiness check or GPU lease.
            with guard.hold(self.api, task_id=task, purpose='tts_cpu_render'):
                wav = self.executor.render(request, scratch, stop, observe=lambda phase: self.store.heartbeat(task, phase))
                metrics = audio_metadata(wav, max_seconds=self.config.max_duration_seconds)
                self.store.finish(task, wav=wav, metadata=metrics)
        except RenderError as exc:
            self.store.finish(task, code=exc.code)
        except BackendUnavailable:
            self.store.finish(task, code='sleep_unavailable')
        except ValueError:
            self.store.finish(task, code='output_invalid')
        except OSError:
            self.store.finish(task, code='tts_io_failed')
        finally:
            if created and not scratch.is_symlink() and scratch.is_dir():
                shutil.rmtree(scratch)
        self.store.prune(self.config.retention_seconds, self.config.max_results)

    def _loop(self, stop):
        recovering = True
        maintain_at = 0
        while not stop.is_set():
            try:
                if recovering:
                    self.store.recover()
                    _clean_all_scratch(self.store.home)
                    recovering = False
                if time.monotonic() >= maintain_at:
                    self.store.prune(self.config.retention_seconds, self.config.max_results)
                    self.store.reconcile_marker()
                    maintain_at = time.monotonic() + 60
                request = self.store.claim(model_group=self.model_group)
                if request is not None:
                    self._run_one(request, stop)
                    continue
            except Exception:
                # Never leak exceptions containing child text or stop the GPU worker on a CPU fault.
                LOG.error('CPU speech lane fault; recovering interrupted work before next claim')
                recovering = True
                if stop.wait(1):
                    return
            stop.wait(.25)

    @contextmanager
    def running(self, stop):
        # Only run inside the existing detached worker singleton, not in each frontend.
        thread = Thread(target=self._loop, args=(stop,), name='bridge-tts-cpu')
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
