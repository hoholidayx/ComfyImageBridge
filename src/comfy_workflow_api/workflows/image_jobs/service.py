"""Durable single-image jobs shared by service adapters."""
from contextlib import contextmanager, nullcontext
from datetime import datetime
from functools import partial
from ...platforms import locks as fcntl
import hashlib
import json
import logging
import secrets
from pathlib import Path
import sqlite3
import tempfile
import time
import uuid

from ...backend import BackendUnavailable, ExternalGpuBusy, OutputUnavailable, ThermalPaused, WorkflowRejected
from ...client import APIError, png_file_size, png_size
from ...task_status import TERMINAL
from ...task_status.comfy import register
from ...task_status.view import status_detail
from .. import h3_image
from ..h3_image.backend import H3ImageUnavailable
from ..image_contract import SEED_BITS
from ..image_models import enabled_models, validate_pose_control
from ..qwen_uni import pose
from ..qwen_uni.contract import CHATR, MAX_REFERENCES, chatr_backend, default_model, default_preset
from .request import ImageJobError, canonical_task_id, normalize_request
from .store import ImageJobStore


LOG = logging.getLogger('comfy_workflow_api.image_jobs')


def _fingerprint(payload, idempotency_context):
    identity = payload if idempotency_context is None else [payload, idempotency_context]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _pose_feedback(row):
    # The admission context survives input cleanup and a later change of ChatR backend.
    context = json.loads(row['context']) if row['context'] else {}
    return {key: context[key] for key in ('pose_control_supported', 'pose_control_reason') if key in context}


@contextmanager
def worker_lock(home):
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (home / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class ImageJobs:
    def __init__(self, api, readiness=None, *, environment=None, wait_for_environment=False):
        self.api = api
        self.readiness = readiness
        self.environment = environment
        self.wait_for_environment = wait_for_environment
        self.progress_feed = None
        self.home = api.data / 'image-jobs'
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.max_pending = api.settings['image_jobs']['max_pending_tasks']
        self.max_results = api.settings['retention']['max_tasks']
        if type(self.max_results) is not int or self.max_results < 1:
            raise ValueError('retention.max_tasks must be a positive integer')
        self.poll_interval = api.settings['poll_interval']
        self.reconcile_seconds = api.settings['wait_timeout']
        self.store = ImageJobStore(self.home)

    @property
    def models(self):
        return enabled_models(self.api.settings)

    def default_preset(self, model):
        return h3_image.DEFAULT_PRESET if model == h3_image.MODEL else default_preset(model, self.api.settings)

    @property
    def max_images(self):
        if h3_image.MODEL in self.models:
            return max(MAX_REFERENCES, self.api.settings['h3_image']['max_images'])
        return MAX_REFERENCES

    @staticmethod
    def _public(row):
        result = {'task_id': row['task_id'], 'state': row['state']}
        result.update(_pose_feedback(row))
        if 'pose_control_supported' in result and row['state'] == 'completed' and row['result']:
            # Keep status and replay available. result() owns artifact validation.
            try:
                metadata = json.loads(row['result'])
            except (TypeError, ValueError):
                metadata = None
            for key in ('pose_control_applied', 'pose_control_reason'):
                if isinstance(metadata, dict) and key in metadata:
                    result[key] = metadata[key]
        if row['error_code'] is not None:
            result['error_code'] = row['error_code']
        return result

    @staticmethod
    def _existing(row, fingerprint, pose_fingerprint):
        expected = pose_fingerprint if row['pose_supported'] else fingerprint
        if row['fingerprint'] != expected:
            raise ImageJobError('request_conflict', 'Request ID was used with different image parameters')
        return ImageJobs._public(row)

    def _check_ready(self):
        if self.environment is not None:
            self.environment.require_gpu_available()
        if not self.wait_for_environment:
            self.api.runtime.require_ready(self.readiness)

    def _admission_ready(self, instance_id):
        return self.api.runtime.admission_ready(instance_id, self.readiness)

    def submit(self, request_id, prompt, preset=None, size='auto', seed=None, images=(), *, model=None, pose_control=False,
               idempotency_context=None):
        task_id = canonical_task_id(request_id)
        images = tuple(images)
        if model is None:
            model = default_model(self.api.settings)
        payload = normalize_request(prompt, preset, size, seed, images, model, settings=self.api.settings)
        try:
            validate_pose_control(payload['workflow'], pose_control)
        except WorkflowRejected as exc:
            raise ImageJobError(exc.code, str(exc), field='pose_control') from exc
        fingerprint = _fingerprint(payload, idempotency_context)
        pose_fingerprint = (_fingerprint({**payload, 'pose_control': True}, idempotency_context)
                            if pose_control else fingerprint)
        row = self.store.find(task_id)
        if row is not None:
            return self._existing(row, fingerprint, pose_fingerprint)
        # Pin the backend and PoseStudio support when the task is accepted.
        if model == CHATR:
            payload['chatr_backend'] = chatr_backend(self.api.settings)
        pose_reason = pose.bypass_reason(payload['workflow'], model, payload.get('chatr_backend'), len(images))
        pose_supported = pose_reason is None
        pose_info = {}
        if pose_control:
            pose_info['pose_control_supported'] = pose_supported
            if pose_supported:
                payload['pose_control'] = True
            else:
                pose_info['pose_control_reason'] = pose_reason
        request = json.dumps(payload, sort_keys=True)
        try:
            if model not in self.models:
                raise ImageJobError('model_not_found', f'Image model {model} is disabled', field='model')
            canvas = payload['output_size']
            references = [png_size(data) for data in images]
            if model == h3_image.MODEL:
                try:
                    canvas = h3_image.check_budget(self.api.settings['h3_image'], canvas, references)
                except ValueError as exc:
                    raise ImageJobError('invalid_request', str(exc)) from exc
                def accepted_h3_request():
                    seed = payload['seed'] if payload['seed'] is not None else str(secrets.randbits(SEED_BITS))
                    return json.dumps({**payload, 'seed': seed, 'output_size': canvas}, sort_keys=True)

                request = accepted_h3_request

            with self.api.runtime.accepting(task_id):
                self._check_ready()
                context = {'kind': 'image', 'model': model, 'preset': payload['preset'], 'reference_count': len(images), **pose_info,
                           **{k: canvas[k] for k in ('width', 'height', 'aspect_ratio') if k in canvas}}
                cohort = [payload.get('chatr_backend', model), payload['preset'], canvas, references]
                accepted_fingerprint = pose_fingerprint if pose_supported else fingerprint
                row = self.store.accept(task_id, accepted_fingerprint, request, images, self.max_pending,
                                        context=context, cohort=cohort, pose_supported=pose_supported)
        except (ImageJobError, BackendUnavailable) as exc:
            row = self.store.find(task_id)
            if row is not None:
                return self._existing(row, fingerprint, pose_fingerprint)
            if isinstance(exc, BackendUnavailable):
                raise ImageJobError(getattr(exc, 'code', 'backend_unavailable'), str(exc)) from exc
            raise
        if row is not None:
            return self._existing(row, fingerprint, pose_fingerprint)
        return {'task_id': task_id, 'state': 'pending', **pose_info}

    def status(self, task_id):
        task_id = canonical_task_id(task_id)
        with self.store.transaction() as db:
            db.execute('BEGIN')
            row = self.store._find(db, task_id)
            if row is None:
                raise ImageJobError('task_not_found', 'Image task was not found')
            result = self._public(row)
            snapshot = None
            if self.environment is not None and row['state'] not in TERMINAL:
                snapshot = getattr(self.environment, 'status_snapshot', lambda: None)()
                if row['prompt_id'] and row['state'] in ('submitting', 'queued', 'running', 'submission_uncertain'):
                    error = self.environment.external_error(prompt_id=row['prompt_id'])
                    if error is not None:
                        result['environment_error'] = error
            result['status_detail'] = status_detail(db, row, 'image', self.api.data, environment=snapshot,
                                                    environment_error=result.get('environment_error'),
                                                    include_peer=any(self.api.settings.get(adapter, {}).get('enabled')
                                                                     for adapter in ('omni', 'h3_dwd')))
        return result

    def result(self, task_id):
        row = self.store.result(canonical_task_id(task_id))
        if row is None:
            raise ImageJobError('task_not_found', 'Image task was not found')
        if row['state'] == 'expired':
            raise ImageJobError('result_expired', 'Image result has expired')
        if row['error_code'] == 'output_invalid':
            raise ImageJobError('output_invalid', 'Stored image failed verification')
        if row['state'] != 'completed':
            raise ImageJobError('result_not_ready', 'Image result is unavailable for this task state')
        try:
            metadata = json.loads(row['result'])
            if metadata['task_id'] != task_id:
                raise ValueError('Stored image metadata belongs to a different task')
            self._verify_output(row['png'], metadata)
        except (KeyError, TypeError, ValueError) as exc:
            self.store.invalidate_result(task_id)
            raise ImageJobError('output_invalid', 'Stored image failed verification') from exc
        return metadata, row['png']

    def _before_prompt(self, task_id, backend_id, prompt_id):
        # The saved SDK output must survive cleanup even if the process dies
        # after fetching it and before committing the MCP result transaction.
        self.api.pin_result(backend_id, True)
        self.store.record_prompt(task_id, prompt_id, self.api.effective_seed(backend_id))

    def _release_pin(self, backend_id, error_code=None):
        if backend_id is not None:
            try:
                self.api.pin_result(backend_id, False, discarded=error_code in ('output_unavailable', 'output_invalid'))
            except OSError:
                LOG.error('Unable to release result retention pin')

    def _submit_pending(self, job):
        task_id = job['task_id']
        try:
            if self.environment is not None:
                self.environment.require_dispatch()
            if self.wait_for_environment:
                self.api.runtime.require_ready(self.readiness)
        except ExternalGpuBusy as exc:
            self._finish(task_id, 'failed', exc.code)
            return
        except BackendUnavailable as exc:
            if time.time() - job['created'] >= self.reconcile_seconds:
                self._finish(task_id, 'failed', 'backend_unavailable')
            else:
                self.store.phase(task_id, reason=getattr(exc, 'code', 'backend_unavailable'))
            return
        request = json.loads(job['request'])
        backend_id = str(uuid.uuid4())
        seed = int(request['seed']) if request['seed'] is not None else 0
        excluded = self.store.begin_submission(task_id, backend_id, seed, request['image_hashes'])
        workflow = request['workflow']
        effective = {key: request[key] for key in ('prompt', 'preset', 'output_size')}
        if request.get('pose_control'):
            effective['pose_control'] = True
        if workflow != h3_image.MODEL:
            effective['model'] = request['model']
        effective['seed'] = seed
        options = {}
        if request['model'] == CHATR:
            options['_chatr_backend'] = request['chatr_backend']
        if self.progress_feed is not None:
            options['progress_binding'] = partial(register, self.store.database, task_id, client_id=self.progress_feed.arm())
        try:
            with tempfile.TemporaryDirectory(dir=self.home, prefix='submit-') as scratch:
                if request['image_hashes']:
                    effective['images'] = []
                    for reference in self.store.references(task_id):
                        path = Path(scratch) / f"{reference['position'] + 1}.png"
                        path.write_bytes(reference['png'])
                        effective['images'].append(str(path))
                    if len(effective['images']) != len(request['image_hashes']):
                        raise ValueError('Saved references are incomplete')
                self.api.submit(workflow, effective, task_id=backend_id, readiness=self._admission_ready,
                                _edit_seed_exclusions=excluded,
                                check_dispatch=self.environment.require_dispatch if self.environment is not None else None,
                                before_prompt=lambda prompt_id: self._before_prompt(task_id, backend_id, prompt_id),
                                **options)
        except ExternalGpuBusy as exc:
            self._finish(task_id, 'failed', exc.code)
            return
        except H3ImageUnavailable as exc:
            LOG.warning('H3 Image preflight failed for %s: %s', task_id, exc)
            self._finish(task_id, 'failed', 'h3_image_unavailable')
            return
        except WorkflowRejected as exc:
            LOG.warning('Image workflow preflight failed for %s: %s', task_id, exc)
            self._finish(task_id, 'failed', exc.code)
            return
        except BackendUnavailable as exc:
            retry_pose = request.get('pose_control', False)
            if ((self.wait_for_environment or retry_pose or isinstance(exc, ThermalPaused))
                    and not self.store.prompt_id(task_id)
                    and time.time() - job['created'] < self.reconcile_seconds):
                self.api.abandon_unsubmitted(backend_id)
                self._release_pin(backend_id)
                next_check = time.time() + self.poll_interval if retry_pose else None
                self.store.restore_pending(task_id, getattr(exc, 'code', 'backend_unavailable'), next_check=next_check)
            else:
                self._finish(task_id, 'failed', 'backend_unavailable')
            return
        except (ValueError, OSError, RuntimeError):
            # The durable marker differentiates an attempted POST from preparation.
            dispatched = self.store.prompt_id(task_id)
            if dispatched:
                self._record_state(task_id, 'submission_uncertain', 'submission_uncertain')
            else:
                self.api.abandon_unsubmitted(backend_id)
                self._finish(task_id, 'failed', 'generation_failed')
            return
        self._record_state(task_id, 'queued')

    def _record_state(self, task_id, state, code=None, *, phase=None, started=None):
        now = time.time()
        with self.store.transaction() as db:
            job = self.store.progress(db, task_id)
            if state == 'submission_uncertain':
                since = job['uncertain_since']
                since = since if since is not None else now
                next_check = now + self.poll_interval if now - since < self.reconcile_seconds else None
            else:
                since, next_check = None, now + self.poll_interval
            self.store.mark_observed(db, task_id, state, code, since, next_check, phase=phase, started=started)
        if next_check is None:
            self._release_pin(job['backend_id'])

    def _finish(self, task_id, state, code=None, result=None, png=None):
        backend_id = self.store.finish(task_id, state, code, result, png, self.max_results)
        self._release_pin(backend_id, code)
        self.store.vacuum()

    def _collect(self, job):
        task_id = job['task_id']
        with self.api.fetched(job['backend_id'], reuse_saved=True) as receipt:
            if len(receipt.get('outputs', [])) != 1:
                raise ValueError('Expected one PNG output')
            image = receipt['outputs'][0]
            png = Path(image['path']).read_bytes()
            result = {'task_id': task_id, 'width': image['width'], 'height': image['height'], 'sha256': image['sha256'],
                      'seed_used': str(image['seed_used'])}
            if receipt.get('workflow') == h3_image.MODEL:
                canvas = receipt['request_used']['output_size']
                if (image['width'], image['height']) != (canvas['width'], canvas['height']):
                    raise ValueError('H3 Image returned an unexpected PNG canvas')
                result['model'] = h3_image.MODEL
                # Use the dispatched graph, even when collecting after a restart or upgrade.
                if sampling := receipt.get('sampling_config'):
                    result['sampling_config'] = {**sampling, 'seed': str(sampling['seed'])}
            else:
                result.update(model=receipt['request_used']['model'], preset=receipt['request_used']['preset'])
            feedback = _pose_feedback(job)
            if feedback:
                result.update(feedback)
                if 'model_config' in receipt:
                    result['pose_control_applied'] = pose.POSE_NODE in receipt['model_config']
                    if feedback['pose_control_supported'] and not result['pose_control_applied']:
                        result['pose_control_reason'] = 'pose_node_absent'
            self._verify_output(png, result)
            self._finish(task_id, 'completed', result=result, png=png)

    @staticmethod
    def _verify_output(png, metadata):
        png_file_size(png, expected_size=(metadata['width'], metadata['height']))
        if hashlib.sha256(png).hexdigest() != metadata['sha256']:
            raise ValueError('Output verification failed')

    def _retry_collect(self, task_id):
        now = time.time()
        since = self.store.output_wait_start(task_id, now)
        if now - since >= self.reconcile_seconds:
            self._finish(task_id, 'failed', 'output_unavailable')
        else:
            self._record_state(task_id, 'running', phase='collecting')

    def _observe(self, job):
        task_id = job['task_id']
        if job['state'] == 'submitting' and job['prompt_id'] is None:
            self.api.abandon_unsubmitted(job['backend_id'])
            self._release_pin(job['backend_id'])
            self.store.restore_pending(task_id)
            return
        try:
            observed = self.api.status(job['backend_id'])
            state = observed['state']
        except FileNotFoundError:
            self._record_state(task_id, 'submission_uncertain', 'submission_uncertain')
            return
        except (ValueError, OSError, RuntimeError, AttributeError, KeyError, TypeError):
            # Bound reconciliation after losing contact with an already dispatched job.
            code = job['error_code'] or 'backend_status_unavailable'
            self._record_state(task_id, 'submission_uncertain', code)
            return
        if state == 'completed':
            self.store.phase(task_id, 'verifying')
            try:
                self._collect(job)
            except (ValueError, KeyError, TypeError):
                self._finish(task_id, 'failed', 'output_invalid')
            except (OutputUnavailable, FileNotFoundError):
                self._finish(task_id, 'failed', 'output_unavailable')
            except APIError as exc:
                if exc.status == 404:
                    self._finish(task_id, 'failed', 'output_unavailable')
                else:
                    self._retry_collect(task_id)
            except (OSError, RuntimeError):
                self._retry_collect(task_id)
        elif state in ('failed', 'cancelled', 'interrupted_by_restart'):
            self._finish(task_id, 'failed', observed.get('error_code') or (state if state != 'failed' else 'generation_failed'))
        elif state in ('queued', 'running'):
            started = None
            if state == 'running':
                stamp = observed.get('running_since')
                try:
                    started = datetime.fromisoformat(stamp).timestamp()
                except (TypeError, ValueError, OverflowError, OSError):
                    started = time.time()  # This poll confirmed execution even without an older usable timestamp.
            self._record_state(task_id, state, started=started)
        else:
            self._record_state(task_id, 'submission_uncertain', 'submission_uncertain')

    def pending_created(self):
        job = self.store.next_job(pending=True)
        return job['created'] if job is not None else None

    def observe_next(self):
        return self.tick(pending=False)

    def dispatch_next(self):
        return self.tick(pending=True)

    def tick(self, *, pending=None):
        job = self.store.next_job(pending=pending)
        if job is None:
            return False
        if job['state'] == 'pending':
            self._submit_pending(job)
        else:
            self._observe(job)
        return True

    def run(self, stop, *, worker_lifespan=nullcontext, tick=None):
        with worker_lock(self.home):
            self.run_locked(stop, worker_lifespan=worker_lifespan, tick=tick)

    def run_locked(self, stop, *, worker_lifespan=nullcontext, tick=None):
        """Recover and dispatch while the caller owns this data directory's worker lock."""
        tick = tick or self.tick
        for job in self.store.results_to_unpin():
            self._release_pin(job['backend_id'], job['error_code'])
        # The durable input copies survive an interrupted staging directory.
        for folder in self.home.glob('submit-*'):
            if folder.is_dir() and not folder.is_symlink():
                for path in folder.glob('*.png'):
                    path.unlink()
                folder.rmdir()
        with worker_lifespan():
            while not stop.is_set():
                try:
                    tick()
                except (OSError, sqlite3.Error):
                    LOG.error('Unable to access image job storage; the worker will retry')
                stop.wait(self.poll_interval)
