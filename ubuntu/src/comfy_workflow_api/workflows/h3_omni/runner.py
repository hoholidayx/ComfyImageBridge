"""Local guarded executor shared by the versioned H3 Omni workflows."""
import argparse
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
from urllib.parse import urlencode

from ...api import WorkflowAPI
from ...backend import BackendBusy, WorkflowRejected
from ...client import APIError
from ...operations.hardware import thermal_guard
from ...operations.hardware.task_resources import TaskResources
from ...settings import service_paths
from ...storage import is_job_id, read_json, write_json
from . import max_av_image_pixels, max_total_image_pixels
from .compiler import (
    check_live, compile_graph, default_dimensions, default_resolution, dimensions_allowed,
    output_namespace, parse_resolution, snapshot, workflow_id,
)
from .inputs import normalize_guides, validate_omni_pngs
from .video import verify_mp4

input_namespace = 'comfy-bridge-omni'
max_mp4_bytes = 128 * 1024**2
reference_extensions = {'reference_mp4': '.mp4', 'reference_wav': '.wav'}
staged_filename = re.compile(r'([0-9a-f]{64})(\.png|\.mp4|\.wav)', re.ASCII)


def queue_ids(queue, key):
    rows = queue[key]
    if not isinstance(rows, list) or any(
        not isinstance(row, list) or len(row) < 2 or not isinstance(row[1], str) for row in rows
    ):
        raise ValueError('ComfyUI queue state is unknown')
    return {row[1] for row in rows}


def write_video(scope, data):
    with tempfile.NamedTemporaryFile(dir=scope, suffix='.mp4', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    return temporary


class OmniRunner:
    workflow = workflow_id
    compiler_revision = 1
    previous_compiler_revisions = ()

    def __init__(self, api):
        self.api = api
        self.client = api.client
        self.home = api.data / 'omni-runs'
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        snapshot_hash = snapshot()[0]['snapshot_sha256']
        self.version = self._compiler_version(self.compiler_revision, snapshot_hash)
        previous = (self._compiler_version(revision, snapshot_hash) for revision in self.previous_compiler_revisions)
        self.compatible_versions = (self.version, self._legacy_version(snapshot_hash), *previous)
        config = api.settings['omni']
        self.output_dimensions = config.get('output_dimensions')
        self.image_pixel_budget = config.get('max_total_image_pixels', max_total_image_pixels)
        self.pci = Path('/sys/bus/pci/devices') / config['gpu_pci']

    def _compiler_version(self, revision, snapshot_hash):
        return sha256(f'{self.workflow}:{revision}:{snapshot_hash}'.encode('ascii')).hexdigest()

    def _legacy_version(self, snapshot_hash):
        return snapshot_hash

    def scope(self, task_id):
        if not is_job_id(task_id):
            raise ValueError('Invalid Omni task ID')
        return self.home / task_id

    def result_path(self, task_id):
        return self.scope(task_id) / 'result.mp4'

    normalize = staticmethod(normalize_guides)

    def validate_inputs(self, inputs):
        budget = self.image_pixel_budget
        if reference_extensions.keys() & inputs.keys():
            budget = min(budget, max_av_image_pixels)
        validate_omni_pngs(inputs, budget)

    def check_admission(self, payload):
        resolution = payload.get('resolution', default_resolution)
        if not dimensions_allowed(parse_resolution(resolution), self.output_dimensions):
            raise WorkflowRejected('invalid_request', f'H3 Omni resolution {resolution} is not enabled on this Bridge')

    def compile_task(self, job, payload, paths):
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths['first_png'], paths['last_png'],
                             resolution=payload.get('resolution', default_resolution))

    def _require_ready(self):
        self.api.runtime.require_ready(None)
        queue = self.client.request('/queue', timeout=3)
        if queue_ids(queue, 'queue_running') or queue_ids(queue, 'queue_pending'):
            raise BackendBusy
        sample = thermal_guard.sample(self.pci)
        if (not sample['thermal_fresh'] or 'MemAvailable' not in sample
                or thermal_guard.Guard().evaluate(sample)[0] == 'stop'):
            raise RuntimeError('H3 Omni thermal telemetry is unavailable')
        busy = int((self.pci / 'gpu_busy_percent').read_text().strip())
        if not 0 <= busy <= 100:
            raise ValueError('GPU utilization is unknown')
        if busy:
            raise BackendBusy
        return sample

    def start(self, job, payload, inputs, slot):
        task_id = job['task_id']
        scope = self.scope(task_id)
        if scope.exists():
            raise ValueError('Omni already has a dispatch record')
        self._require_ready()
        filenames = {role: sha256(data).hexdigest() + reference_extensions.get(role, '.png')
                     for role, data in inputs.items()}
        folder = f'{input_namespace}/{task_id}'
        graph = self.compile_task(job, payload, {role: f'{folder}/{name}' for role, name in filenames.items()})
        check_live(self.client, graph)
        self._require_ready()
        scope.mkdir(mode=0o700)
        for filename, data in {name: inputs[role] for role, name in filenames.items()}.items():
            (scope / filename).write_bytes(data)
        write_json(scope / 'graph.json', graph)
        write_json(scope / 'receipt.json', {
            'task_id': task_id, 'state': 'staged', 'template_version': self.version,
            'graph_sha256': sha256(json.dumps(graph, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            'inputs': list(filenames.values()),
            'width': graph['136']['inputs']['width'],
            'height': graph['136']['inputs']['height'],
            'require_audio': bool(reference_extensions.keys() & inputs.keys()),
        })
        try:
            with (scope / 'worker.lock').open('ab') as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                subprocess.Popen([sys.executable, '-m', type(self).__module__, '--root', str(self.api.root),
                                  '--base-url', self.client.base_url, task_id],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, pass_fds=(slot.fileno(), owner.fileno()))
        except OSError:
            self._set_state(scope, 'failed', 'worker_unavailable')
            raise

    def _set_state(self, scope, state, error=None, **fields):
        receipt = read_json(scope / 'receipt.json')
        receipt.update(state=state, error_code=error, **fields)
        write_json(scope / 'receipt.json', receipt)
        return receipt

    def _guard_call(self, path, data=None):
        return self.client.request(path, 'POST' if data is not None else 'GET', data, timeout=2)

    def _upload_inputs(self, scope, task_id, filenames):
        folder = f'{input_namespace}/{task_id}'
        for name in dict.fromkeys(filenames):
            match = staged_filename.fullmatch(name)
            if match is None:
                raise ValueError('Unexpected frozen Omni input filename')
            digest, extension = match.groups()
            source = scope / name
            data = source.read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError('Frozen Omni input changed')
            if extension == '.png':
                path = self.client.upload(source, task_id, digest, namespace=input_namespace)
            else:
                path = self.client.upload_media(data, task_id, name, namespace=input_namespace)
            if path != f'{folder}/{name}':
                raise ValueError('Unexpected ComfyUI upload receipt')
            query = urlencode(dict(filename=name, subfolder=folder, type='input'))
            uploaded = self.client.request('/view?' + query, binary=True, max_bytes=len(data))
            if sha256(uploaded).hexdigest() != digest:
                raise ValueError('Uploaded Omni input changed')

    def _poll(self, scope, task_id):
        receipt = read_json(scope / 'receipt.json')
        prompt_id = receipt.get('prompt_id')
        if not is_job_id(prompt_id):
            return receipt
        item = self.client.request('/history/' + prompt_id, timeout=3).get(prompt_id)
        if item:
            state = item.get('status', {})
            messages = state.get('messages', [])
            if state.get('status_str') == 'error' or any(event and event[0] == 'execution_interrupted' for event in messages):
                return self._set_state(scope, 'failed', 'execution_failed')
            if state.get('status_str') == 'success' and state.get('completed'):
                output = item.get('outputs', {}).get('92', {})
                folder = f'{output_namespace}/{task_id}'
                files = {entry['filename'] for key in ('images', 'videos', 'gifs') for entry in output.get(key, [])
                         if isinstance(entry, dict) and entry.get('subfolder') == folder and entry.get('type') == 'output'
                         and re.fullmatch(r'clip_[\w-]+\.mp4', str(entry.get('filename')), re.ASCII)}
                if len(files) != 1:
                    return self._set_state(scope, 'failed', 'result_invalid')
                return self._set_state(scope, 'collecting', filename=files.pop())
        queue = self.client.request('/queue', timeout=3)
        if prompt_id in queue_ids(queue, 'queue_running'):
            return receipt if receipt['state'] == 'running' else self._set_state(scope, 'running')
        if prompt_id in queue_ids(queue, 'queue_pending'):
            return receipt if receipt['state'] == 'submitted' else self._set_state(scope, 'submitted')
        return receipt | {'state': 'unknown', 'error_code': 'submission_uncertain'}

    def worker(self, task_id):
        scope = self.scope(task_id)
        receipt = read_json(scope / 'receipt.json')
        finished = Event()
        dispatch_finished = Event()
        thermal_stop = Event()
        thermal_result = {}
        resources = TaskResources(self.pci)

        def cancel(path):
            thermal_stop.set()
            dispatch_finished.wait()
            if dispatched:
                thermal_result.update(thermal_guard.cancel_owned(task_id, task_id, path, self._guard_call))
            return thermal_result

        def supervise():
            guard = thermal_guard.Guard()
            while not finished.is_set():
                started = time.monotonic()
                try:
                    reading = thermal_guard.sample(self.pci)
                    stopped = thermal_guard.tick(guard, reading, 'omni', task_id, scope, cancel)
                except Exception:
                    try:
                        cancel(scope / 'guard-cancel.json')
                    except (OSError, ValueError, RuntimeError):
                        pass
                    return
                resources.observe(reading)
                if stopped:
                    return
                finished.wait(max(0, 1 - (time.monotonic() - started)))

        monitor = Thread(target=supervise, name='omni-thermal')
        dispatched = False
        try:
            if receipt['state'] != 'staged' or receipt['template_version'] not in self.compatible_versions:
                raise ValueError('Unexpected Omni dispatch state')
            graph = read_json(scope / 'graph.json')
            digest = sha256(json.dumps(graph, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            if digest != receipt['graph_sha256']:
                raise ValueError('Omni execution graph changed after staging')
            with self.api.runtime.submitting(task_id, lambda instance: self.api.runtime.admission_ready(instance, None)):
                self._require_ready()
                self._upload_inputs(scope, task_id, receipt['inputs'])
                baseline = self._require_ready()
                self._set_state(scope, 'dispatching', prompt_id=task_id)
                self.api.runtime.ticket(task_id)
                resources.observe(baseline, before_submit=True)
                monitor.start()
                if thermal_stop.is_set():
                    raise ValueError('Thermal guard rejected dispatch')
                dispatched = True
                try:
                    ack = self.client.request('/prompt', 'POST', {'prompt': graph, 'client_id': task_id, 'prompt_id': task_id}, timeout=12)
                    if ack.get('prompt_id') != task_id or ack.get('node_errors'):
                        raise ValueError('ComfyUI acknowledgment does not identify the original task')
                    self._set_state(scope, 'submitted')
                except Exception as exc:
                    if isinstance(exc, APIError) and exc.status == 400:
                        dispatched = False
                        self._set_state(scope, 'failed', 'prompt_rejected')
                        return
                    self._set_state(scope, 'unknown', 'submission_uncertain')
                finally:
                    dispatch_finished.set()
            absent_since = time.monotonic()
            while not finished.wait(1):
                try:
                    state = self._poll(scope, task_id)
                    if state['state'] in ('failed', 'collecting'):
                        break
                    if thermal_stop.is_set() and not monitor.is_alive():
                        confirmed = thermal_result.get('status') in (
                            'interrupted', 'execution_error', 'removed_without_terminal_history')
                        self._set_state(scope, 'failed' if confirmed else 'unknown', 'thermal_stop')
                        break
                    if state['state'] in ('running', 'submitted'):
                        absent_since = time.monotonic()
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    pass
                if time.monotonic() - absent_since >= self.api.settings['wait_timeout']:
                    self._set_state(scope, 'unknown', 'backend_status_unavailable')
                    break
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            self._set_state(scope, 'unknown' if dispatched else 'failed',
                            'submission_uncertain' if dispatched else 'backend_unavailable')
        finally:
            dispatch_finished.set()
            finished.set()
            if monitor.ident is not None:
                monitor.join()
            resources.save(scope)
            self.api.runtime.ticket(task_id, remove=True)

    def status(self, task_id):
        scope = self.scope(task_id)
        receipt = read_json(scope / 'receipt.json')
        if receipt['state'] in ('failed', 'collecting'):
            return receipt
        with (scope / 'worker.lock').open('ab') as owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return receipt
            return self._recover(scope, task_id)

    def _recover(self, scope, task_id):
        state = self._poll(scope, task_id)
        if state['state'] in ('running', 'submitted'):
            # A detached monitor is required from dispatch until the job ends.
            attempt = scope / 'guard-lost-attempted'
            try:
                attempt.touch(exist_ok=False, mode=0o600)
            except FileExistsError:
                return self._set_state(scope, 'unknown', 'guard_lost')
            result = thermal_guard.cancel_owned(task_id, task_id, scope / 'guard-lost.json', self._guard_call)
            if result['status'] in ('interrupted', 'execution_error', 'removed_without_terminal_history'):
                return self._set_state(scope, 'failed', 'guard_lost')
            return self._set_state(scope, 'unknown', 'guard_lost')
        if state['state'] == 'staged':
            return self._set_state(scope, 'failed', 'worker_stopped_before_dispatch')
        return state

    def result(self, task_id, receipt):
        scope = self.scope(task_id)
        result = self.result_path(task_id)
        if not result.exists():
            query = urlencode(dict(filename=receipt['filename'], subfolder=f'{output_namespace}/{task_id}', type='output'))
            data = self.client.request('/view?' + query, binary=True, max_bytes=max_mp4_bytes)
            if len(data) < 12 or data[4:8] != b'ftyp':
                raise ValueError('ComfyUI did not return an MP4')
            temporary = write_video(scope, data)
            try:
                comfy_dir, _, _ = service_paths(self.api.root, self.api.settings)
                width = receipt.get('width', default_dimensions[0])
                height = receipt.get('height', default_dimensions[1])
                verify_mp4(temporary, comfy_dir / '.venv/bin/python', width, height,
                           require_audio=receipt.get('require_audio', False))
                os.replace(temporary, result)
            finally:
                temporary.unlink(missing_ok=True)
        with result.open('rb') as stream:
            return {'bytes': result.stat().st_size, 'sha256': file_digest(stream, 'sha256').hexdigest()}


def main(runner_type=OmniRunner):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('task_id')
    args = parser.parse_args()
    runner_type(WorkflowAPI(args.root, base_url=args.base_url)).worker(args.task_id)


if __name__ == '__main__':
    main()
