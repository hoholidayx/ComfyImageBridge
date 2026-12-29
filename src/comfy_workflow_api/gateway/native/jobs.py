"""Admission, dispatch and recovery for registered native workflow runners."""
from contextlib import nullcontext
from hashlib import file_digest, sha256
import errno
import json
import re
import secrets
import stat
import time
from tempfile import NamedTemporaryFile
import uuid

from ...backend import BackendUnavailable, ExternalGpuBusy, ThermalPaused, WorkflowRejected
from .store import NativeJobStore
from ...workflows.h3_omni.motion import WORKFLOW as MOTION, chains, files
from ...task_status import TERMINAL
from ...task_status.view import status_detail
from ...workflows.video import RUN_DIRECTORY, slow_seconds


request_key_pattern = re.compile(r'[a-zA-Z0-9._-]{1,128}')


class JobError(ValueError):
    def __init__(self, status, code, message, *, details=None):
        super().__init__(message)
        self.status, self.code = status, code
        self.details = details


def request_fingerprint(workflow, normalized, image_hashes):
    signature = json.dumps([workflow, normalized, image_hashes], sort_keys=True, separators=(',', ':'))
    return sha256(signature.encode()).hexdigest()


class Jobs:
    def __init__(self, data, runners, max_pending, *, environment=None, environment_timeout=None,
                 thermal_timeout=None, accepting=nullcontext, video_models=None):
        self.home = data / 'gateway'
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.slot = self.home / 'gpu.lock'
        self.runners = {runner.workflow: runner for runner in runners}
        self.video_models = video_models
        self.max_pending = max_pending
        self.environment = environment
        self.accepting = accepting
        self.environment_timeout = environment_timeout
        self.thermal_timeout = thermal_timeout
        self.store = NativeJobStore(self.home)
        self.motion = self.runners.get(MOTION)
        if self.motion:
            self.motion.store = self.store
            chains.install(self.store)

    @staticmethod
    def _public(row):
        item = {key: row[key] for key in ('task_id', 'workflow', 'version', 'state', 'created')}
        if row['error_code'] is not None:
            item['error_code'] = row['error_code']
        if row['result'] is not None:
            item['result'] = json.loads(row['result'])
        payload = json.loads(row['payload'])
        if row['workflow'] == MOTION:
            c = payload['continuation']
            item['chain_id'] = c['chain_id']
            if c['action'] == 'finalize':
                item['segment_ids'] = c['segment_ids']
            else:
                item.update(segment_id=row['task_id'], parent_segment_id=c.get('parent_segment_id'),
                            last_clip=c.get('last_clip', False))
        preparation = payload.get('preparation')
        if preparation is not None:
            item.update({key: preparation[key] for key in ('requested_resolution', 'actual_resolution', 'warnings')})
            if preparation.get('resource_policy'):
                item.update({key: value for key, value in preparation.items() if key != 'resource_policy'})
                elapsed = item.get('result', {}).get('elapsed_seconds')
                if elapsed is not None:
                    item.update(elapsed_seconds=elapsed, slow=elapsed > slow_seconds)
        return item

    def _replay(self, row, fingerprint, runner, normalized, image_hashes):
        if row['fingerprint'] == fingerprint:
            return self._public(row)
        legacy_payload = getattr(runner, 'legacy_payload', None)
        original = legacy_payload(normalized, json.loads(row['payload'])) if legacy_payload is not None else None
        if original is not None and row['fingerprint'] == request_fingerprint(runner.workflow, original, image_hashes):
            return self._public(row)
        raise JobError(409, 'request_conflict', 'Idempotency key is already bound to other inputs')

    def _by_key(self, db, request_key):
        rows = self.store.by_key(db, request_key)
        if len(rows) > 1:
            raise JobError(409, 'request_conflict', 'Multiple historical tasks share this key. Use task_id to retrieve one.')
        return rows[0] if rows else None

    def submit(self, request_key, workflow, payload):
        if workflow not in self.runners:
            raise JobError(400, 'unknown_workflow', 'Workflow is not enabled')
        runner = self.runners[workflow]
        with self.store.transaction() as db:
            row = self._by_key(db, request_key)
        if row and row['workflow'] != workflow:
            raise JobError(409, 'request_conflict', 'Idempotency key is already bound to another workflow')
        try:
            normalized, inputs = runner.normalize(payload)
        except ValueError as exc:
            raise JobError(400, 'invalid_request', str(exc)) from exc
        image_hashes = {key: sha256(data).hexdigest() for key, data in inputs.items()}
        fingerprint = request_fingerprint(workflow, normalized, image_hashes)
        if row:
            return self._replay(row, fingerprint, runner, normalized, image_hashes)

        # Media inspection can run a subprocess. Allow other submissions and observations to use SQLite meanwhile.
        local = workflow == MOTION and normalized['continuation']['action'] == 'finalize'
        task_id = str(uuid.uuid4())
        try:
            with nullcontext() if local else self.accepting(task_id):
                normalized, inputs = runner.prepare_submission(normalized, inputs)
                runner.check_admission(normalized)
                runner.validate_submission(normalized, inputs)
                if not local and self.environment is not None:
                    self.environment.require_gpu_available()
                with self.store.transaction(immediate=True) as db:
                    row = self._by_key(db, request_key)
                    if row:
                        return self._replay(row, fingerprint, runner, normalized, image_hashes)
                    if self.store.pending_count(db) >= self.max_pending:
                        raise JobError(429, 'queue_full', 'The Bridge native task queue is full')
                    context = {'kind': 'video', 'workflow': workflow}
                    context.update(runner.status_context(normalized))
                    self.store.insert(db, task_id, request_key, fingerprint, workflow, runner.version,
                                      normalized, secrets.randbelow(2**31), inputs, context)
                    if workflow == MOTION:
                        chains.bind(db, task_id, normalized, runner.idle_seconds)
                    return self._public(self._task(db, task_id))
        except WorkflowRejected as exc:
            if workflow == MOTION:
                # A simultaneous replay may have closed the chain during preparation.
                with self.store.transaction() as db:
                    row = self._by_key(db, request_key)
                if row:
                    return self._replay(row, fingerprint, runner, normalized, image_hashes)
            raise JobError(400, exc.code, str(exc), details=exc.details) from exc
        except JobError:
            raise
        except ValueError as exc:
            raise JobError(400, 'invalid_request', str(exc)) from exc
        except BackendUnavailable as exc:
            with self.store.transaction() as db:
                row = self._by_key(db, request_key)
            if row:
                return self._replay(row, fingerprint, runner, normalized, image_hashes)
            raise JobError(503, getattr(exc, 'code', 'backend_unavailable'), str(exc)) from exc

    def _task(self, db, task_id):
        row = self.store.find(db, task_id)
        if row is None:
            raise JobError(404, 'task_not_found', 'Task was not found')
        return row

    def status(self, task_id):
        with self.store.transaction() as db:
            db.execute('BEGIN')
            row = self._task(db, task_id)
            result = self._public(row)
            if row['workflow'] == MOTION:
                result.update(chains.info(db, result['chain_id']))
            snapshot = None
            if self.environment is not None and row['state'] not in TERMINAL:
                snapshot = getattr(self.environment, 'status_snapshot', lambda: None)()
                if row['state'] in ('dispatching', 'submitted', 'running', 'unknown'):
                    error = self.environment.external_error(prompt_id=task_id)
                    if error is not None:
                        result['environment_error'] = error
            result['status_detail'] = status_detail(db, row, 'video', self.home.parent, environment=snapshot,
                                                    environment_error=result.get('environment_error'))
            if 'estimated_seconds' in result:
                elapsed = result['status_detail']['timing']['elapsed_seconds']
                if row['state'] not in TERMINAL and elapsed is not None and elapsed > slow_seconds:
                    result['slow'] = True
        return result

    def list(self, limit, before, request_key):
        rows = self.store.list(limit, before, request_key)
        if request_key is not None:
            return {'items': [self._public(row) for row in rows], 'next_cursor': None}
        return {'items': [self._public(row) for row in rows[:limit]],
                'next_cursor': rows[limit-1]['rowid'] if len(rows) > limit else None}

    def cancel(self, task_id):
        with self.store.transaction(immediate=True) as db:
            row = self._task(db, task_id)
            if row['state'] == 'cancelled':
                return self._public(row)
            if row['state'] != 'queued':
                raise JobError(409, 'task_already_dispatched', 'Only waiting tasks can be cancelled')
            self.store.cancel(db, task_id)
            return self._public(self._task(db, task_id))

    def download_pin(self, task_id):
        # The Windows delete-on-close marker also disappears on process exit.
        with self.store.transaction(immediate=True) as db:
            row = self._task(db, task_id)
            if row['state'] == 'expired':
                raise JobError(409, 'result_expired', 'Video result has expired')
            if row['workflow'] != MOTION or row['state'] != 'completed':
                raise JobError(409, 'result_not_ready', 'The motion result is not ready')
            path = files.output(self.home.parent, task_id, json.loads(row['payload'])['continuation'])
            try:
                return NamedTemporaryFile(dir=path.parent, prefix='.download-')
            except OSError as exc:
                raise JobError(409, 'result_unavailable', 'The motion result is unavailable') from exc

    def result_info(self, task_id):
        with self.store.transaction() as db:
            row = self._task(db, task_id)
            if row['state'] == 'expired':
                raise JobError(409, 'result_expired', 'Video result has expired')
            if row['state'] != 'completed':
                raise JobError(409, 'result_not_ready', 'The task result is not ready')
            runner = self.runners.get(row['workflow'])
            if row['workflow'] == MOTION:
                path = files.output(self.home.parent, task_id, json.loads(row['payload'])['continuation'])
            else:
                path = (runner.result_path(task_id) if runner is not None
                        else self.home.parent / RUN_DIRECTORY / task_id / 'result.mp4')
            metadata = json.loads(row['result'])
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != metadata['bytes']:
                raise JobError(409, 'result_unavailable', 'The stored video no longer matches its receipt')
        except OSError as exc:
            raise JobError(409, 'result_unavailable', 'The verified result is unavailable') from exc
        return path, metadata

    def result(self, task_id):
        # Read the full file only for download, not when returning a link.
        path, metadata = self.result_info(task_id)
        try:
            with path.open('rb') as stream:
                if file_digest(stream, 'sha256').hexdigest() != metadata['sha256']:
                    raise JobError(409, 'result_unavailable', 'The stored video no longer matches its receipt')
        except OSError as exc:
            raise JobError(409, 'result_unavailable', 'The verified result is unavailable') from exc
        return path, metadata

    def _update(self, task_id, state, error=None, *, delay=0, result=None, confirmed=None):
        self.store.update(task_id, state, error, delay, result, confirmed=confirmed)

    def pending(self):
        row = self.store.pending()
        return (row['task_id'], row['created']) if row is not None else None

    def _wait_for_backend(self, row, code='backend_unavailable'):
        timeout = self.thermal_timeout if code == ThermalPaused.code else self.environment_timeout
        expired = timeout is not None and time.time() - row['created'] >= timeout
        self._update(row['task_id'], 'failed' if expired else 'queued', 'backend_unavailable' if expired else code)

    def dispatch(self, task_id, slot):
        claimed = self.store.claim(task_id)
        if not claimed:
            return
        row, inputs = claimed
        try:
            if self.environment is not None:
                self.environment.require_dispatch()
            runner = self.runners[row['workflow']]
            if row['version'] != runner.version:
                self._update(task_id, 'failed', 'workflow_version_unavailable')
                return
            payload = json.loads(row['payload'])
            runner.check_admission(payload)
            runner.start(row, payload, inputs, slot)
        except ExternalGpuBusy as exc:
            self._update(task_id, 'failed', exc.code)
        except WorkflowRejected as exc:
            self._update(task_id, 'failed', exc.code if exc.code != 'unknown_workflow' else 'workflow_unavailable')
        except BackendUnavailable as exc:
            self._wait_for_backend(row, getattr(exc, 'code', 'backend_unavailable'))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            self._update(task_id, 'failed', 'workflow_unavailable')

    def _observe(self, row):
        task_id = row['task_id']
        try:
            runner = self.runners.get(row['workflow'])
            if runner is None:
                self._update(task_id, 'unknown', 'workflow_unavailable', delay=5)
                return
            receipt = runner.status(task_id)
            state = receipt['state']
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            self._update(task_id, 'unknown', 'backend_status_unavailable', delay=5)
            return
        if state == 'collecting':
            self._update(task_id, 'collecting', confirmed=receipt.get('observed_at'))
            try:
                result = runner.result(task_id, receipt)
            except ValueError:
                self._update(task_id, 'failed', 'result_invalid')
            except (OSError, RuntimeError, KeyError, TypeError) as exc:
                full = row['workflow'] == MOTION and isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                self._update(task_id, 'collecting', 'motion_storage_full' if full else 'output_unavailable', delay=5)
            else:
                preparation = json.loads(row['payload']).get('preparation', {})
                if preparation.get('resource_policy'):
                    result['elapsed_seconds'] = round(max(0, time.time() - row['created']), 2)
                self._update(task_id, 'completed', result=result)
        elif state == 'staged':
            self._update(task_id, 'dispatching', delay=1)
        elif state == 'deferred':
            self._wait_for_backend(row, receipt.get('error_code') or 'backend_unavailable')
        else:
            self._update(task_id, state, receipt.get('error_code'), delay=5 if state == 'unknown' else 1,
                         confirmed=receipt.get('observed_at'))

    def observe_next(self):
        local = self.motion and self.motion.local
        row = self.store.observing(skip_local=bool(local and local.is_alive()))
        if row is None:
            return
        if row['workflow'] == MOTION and json.loads(row['payload'])['continuation']['action'] == 'finalize':
            if self.motion and row['version'] == self.motion.version:
                self.motion.collect_final(row)
            else:
                self._update(row['task_id'], 'unknown', 'workflow_unavailable', delay=5)
            return
        self._observe(row)
