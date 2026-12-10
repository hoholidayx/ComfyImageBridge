"""Local guarded executor shared by the versioned H3 Omni workflows."""
import argparse
from contextlib import nullcontext
from hashlib import file_digest, sha256
import json
from math import log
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
from ...backend import BackendUnavailable, ExternalGpuBusy, ThermalPaused, WorkflowRejected
from ...client import APIError
from ...platforms.locks import flock, LOCK_EX, LOCK_NB
from ...settings import service_paths
from ...storage import is_job_id, read_json, write_json
from ...task_diagnostics import THERMAL_STOP, thermal_interruption
from ...task_status.comfy import register
from . import max_av_image_pixels, max_total_image_pixels
from .compiler import (
    check_live, compile_graph, default_dimensions, default_resolution, dimensions_allowed,
    max_output_side, output_namespace, parse_resolution, snapshot, workflow_id,
)
from .inputs import normalize_guides, prepare_omni_pngs, validate_omni_pngs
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
    stream = tempfile.NamedTemporaryFile(dir=scope, suffix='.mp4', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary


class OmniRunner:
    workflow = workflow_id
    compiler_revision = 2
    previous_compiler_revisions = (1,)

    def __init__(self, api):
        self.api = api
        self.client = api.client
        self.windows = os.name == 'nt'
        self.environment = None
        if not self.windows:
            from ...operations.environment_monitor import EnvironmentView
            self.environment = EnvironmentView(api.data)
        self.home = api.data / 'omni-runs'
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        snapshot_hash = snapshot()[0]['snapshot_sha256']
        self.version = self._compiler_version(self.compiler_revision, snapshot_hash)
        previous = (self._compiler_version(revision, snapshot_hash) for revision in self.previous_compiler_revisions)
        self.compatible_versions = (self.version, self._legacy_version(snapshot_hash), *previous)
        config = api.settings['omni']
        self.output_dimensions = config.get('output_dimensions')
        self.image_profiles = {parse_resolution(item['resolution']): item['max_images']
                               for item in config.get('image_profiles', [])}
        self.image_capacities = {default_dimensions: 11}
        if self.output_dimensions:
            limits = self.output_dimensions
            widths = range(limits['min_width'], min(limits['max_width'], max_output_side) + 1, limits['width_step'])
            heights = range(limits['min_height'], min(limits['max_height'], max_output_side) + 1, limits['height_step'])
            self.image_capacities.update(((w, h), 11) for w in widths if w >= 32 and w % 16 == 0
                                         for h in heights if h >= 32 and h % 16 == 0)
        self.image_capacities.update(self.image_profiles)
        self.image_pixel_budget = config.get('max_total_image_pixels', max_total_image_pixels)
        self.pci = None if self.windows else Path('/sys/bus/pci/devices') / config['gpu_pci']
        self.progress_feed = None

    @staticmethod
    def status_context(payload):
        width, height = parse_resolution(payload.get('resolution', default_resolution))
        return {'width': width, 'height': height, 'frames': payload.get('target_frames', 124), 'fps': 24}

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

    def prepare_submission(self, payload, inputs):
        # Native AV and retake keep their own admission contracts and image budgets.
        if reference_extensions.keys() & inputs.keys():
            return payload, inputs
        requested = payload.get('resolution', default_resolution)
        actual = self.image_resolution(requested, len(inputs))
        prepared, warnings = prepare_omni_pngs(inputs, self.image_pixel_budget)
        if actual != requested:
            warnings.insert(0, {'code': 'resolution_adjusted', 'from': requested, 'to': actual})
        receipt = {'requested_resolution': requested, 'actual_resolution': actual, 'warnings': warnings,
                   'image_count': len(inputs)}
        payload = {**payload, 'preparation': receipt}
        if actual == default_resolution:
            payload.pop('resolution', None)
        else:
            payload['resolution'] = actual
        return payload, prepared

    def image_bounds(self, width, height, image_count):
        orientation = (width > height) - (width < height)
        return [(w, h) for (w, h), capacity in self.image_capacities.items()
                if image_count <= capacity and (w > h) - (w < h) == orientation]

    def image_resolution(self, requested, image_count):
        width, height = parse_resolution(requested)
        matching = self.image_bounds(width, height, image_count)
        if not matching:
            raise WorkflowRejected('invalid_request', f'No verified H3 Omni resolution for {requested} with {image_count} images')
        if self.image_profiles:
            sizes = []
            for max_width, max_height in matching:
                fitted_width = min(width, max_width, width * max_height // height)
                fitted_height = min(height, max_height, height * max_width // width)
                sizes.append((max(32, fitted_width // 2 * 2), max(32, fitted_height // 2 * 2)))
            return '{}x{}'.format(*max(sizes, key=lambda size: size[0] * size[1]))
        long_side = max(width, height)
        capped_side = min(long_side, max_output_side)
        narrower = [(w, h) for w, h in matching
                    if w * long_side <= width * capped_side and h * long_side <= height * capped_side]
        aspect = log(width / height)
        pixels = width * height * (capped_side / long_side)**2
        best = min(narrower or matching,
                   key=lambda size: (abs(log(size[0] / size[1]) - aspect),
                                     abs(size[0] * size[1] - pixels), size[0] * size[1], size))
        return '{}x{}'.format(*best)

    def validate_inputs(self, inputs):
        budget = self.image_pixel_budget
        if reference_extensions.keys() & inputs.keys():
            budget = min(budget, max_av_image_pixels)
        validate_omni_pngs(inputs, budget)

    def check_admission(self, payload):
        resolution = payload.get('resolution', default_resolution)
        width, height = parse_resolution(resolution)
        preparation = payload.get('preparation', {})
        if self.image_profiles and 'image_count' in preparation:
            requested = parse_resolution(preparation['requested_resolution'])
            bounds = self.image_bounds(*requested, preparation['image_count'])
            allowed = min(width, height) >= 32 and width % 2 == height % 2 == 0 and any(
                width <= max_width and height <= max_height for max_width, max_height in bounds
            )
        else:
            size = (width, height)
            allowed = size in self.image_profiles or dimensions_allowed(size, self.output_dimensions)
        if not allowed:
            raise WorkflowRejected('invalid_request', f'H3 Omni resolution {resolution} is not enabled on this Bridge')

    def compile_task(self, job, payload, paths):
        return compile_graph(job['task_id'], payload['prompt'], job['seed'], paths.get('first_png'), paths.get('last_png'),
                             resolution=payload.get('resolution', default_resolution))

    def _require_dispatch(self):
        if self.environment is not None:
            self.environment.require_dispatch()

    def _require_ready(self):
        self._require_dispatch()
        self.api.runtime.require_ready(None)

    def start(self, job, payload, inputs, slot):
        task_id = job['task_id']
        scope = self.scope(task_id)
        staged = scope.exists()
        self._require_ready()
        if not staged:
            self._stage(scope, job, payload, inputs)
        owner = (scope / 'worker.lock').open('ab')
        handed_off = False
        try:
            try:
                flock(owner, LOCK_EX | LOCK_NB)
            except BlockingIOError as exc:
                raise BackendUnavailable('The previous Omni dispatch is still exiting') from exc
            if staged:
                receipt = read_json(scope / 'receipt.json')
                if receipt['state'] != 'deferred' or receipt.get('prompt_id'):
                    raise ValueError('Omni already has a dispatch record')
                self._set_state(scope, 'staged')
            try:
                progress_client_id = self.progress_feed.arm() if self.progress_feed else None
                if self.windows:
                    from ...platforms.windows_omni import start_guarded_worker
                    start_guarded_worker(self.worker, task_id, owner, progress_client_id)
                    handed_off = True
                else:
                    progress = ['--progress-client-id', progress_client_id] if self.progress_feed else []
                    subprocess.Popen([sys.executable, '-m', type(self).__module__, '--root', str(self.api.root), *progress,
                                      '--base-url', self.client.base_url, '--submission-fd', str(slot.fileno()), task_id],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True, pass_fds=(slot.fileno(), owner.fileno()))
            except (OSError, RuntimeError):
                self._set_state(scope, 'failed', 'worker_unavailable')
                raise
        finally:
            if not handed_off:
                owner.close()

    def _stage(self, scope, job, payload, inputs):
        task_id = job['task_id']
        filenames = {role: sha256(data).hexdigest() + reference_extensions.get(role, '.png')
                     for role, data in inputs.items()}
        folder = f'{input_namespace}/{task_id}'
        graph = self.compile_task(job, payload, {role: f'{folder}/{name}' for role, name in filenames.items()})
        check_live(self.client, graph)
        self._require_ready()
        scope.mkdir(mode=0o700)
        for filename, data in {name: inputs[role] for role, name in filenames.items()}.items():
            (scope / filename).write_bytes(data)
        width, height = parse_resolution(payload.get('resolution', default_resolution))
        write_json(scope / 'graph.json', graph)
        write_json(scope / 'receipt.json', {
            'task_id': task_id, 'state': 'staged', 'template_version': self.version,
            'graph_sha256': sha256(json.dumps(graph, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            'inputs': list(filenames.values()),
            'width': width,
            'height': height,
            'require_audio': bool(reference_extensions.keys() & inputs.keys()),
            **({'frames': payload['target_frames']} if 'target_frames' in payload else {}),
        })

    def _set_state(self, scope, state, error=None, **fields):
        receipt = read_json(scope / 'receipt.json')
        receipt.update(state=state, error_code=error, observed_at=time.time(), **fields)
        write_json(scope / 'receipt.json', receipt)
        return receipt

    def _comfy_path(self, path):
        # ComfyUI uses native separators when reporting some saved paths.
        return path.replace('\\', '/') if self.windows and isinstance(path, str) else path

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
            if self._comfy_path(path) != f'{folder}/{name}':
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
            if state.get('status_str') == 'success' and state.get('completed'):
                output = item.get('outputs', {}).get('92', {})
                folder = f'{output_namespace}/{task_id}'
                files = {entry['filename'] for key in ('images', 'videos', 'gifs') for entry in output.get(key, [])
                         if isinstance(entry, dict) and self._comfy_path(entry.get('subfolder')) == folder and entry.get('type') == 'output'
                         and re.fullmatch(r'clip_[\w-]+\.mp4', str(entry.get('filename')), re.ASCII)}
                if len(files) != 1:
                    return self._set_state(scope, 'failed', 'result_invalid')
                return self._set_state(scope, 'collecting', filename=files.pop())
            interrupted = any(event and event[0] == 'execution_interrupted' for event in messages)
            if interrupted and thermal_interruption(scope, prompt_id, receipt.get('service_instance_id')):
                return self._set_state(scope, 'failed', THERMAL_STOP)
            if state.get('status_str') == 'error' or interrupted:
                return self._set_state(scope, 'failed', 'execution_failed')
        queue = self.client.request('/queue', timeout=3)
        for key, phase in (('queue_running', 'running'), ('queue_pending', 'submitted')):
            if prompt_id in queue_ids(queue, key):
                if phase != receipt['state'] or time.time() - receipt.get('observed_at', 0) >= 5:
                    return self._set_state(scope, phase)
                return receipt
        return receipt | {'state': 'unknown', 'error_code': 'submission_uncertain'}

    def worker(self, task_id, submission_slot=None, *, progress_client_id=None):
        scope = self.scope(task_id)
        receipt = read_json(scope / 'receipt.json')
        finished = Event()
        if self.windows:
            from ...platforms.windows_omni import NoTaskResources
            resources = NoTaskResources()
        else:
            from ...operations.hardware.task_resources import TaskResources
            resources = TaskResources(self.pci)

        def observe_resources():
            while not finished.is_set():
                started = time.monotonic()
                resources.sample()
                finished.wait(max(0, 1 - (time.monotonic() - started)))

        sampler = Thread(target=observe_resources, name='omni-resources')
        dispatched = False
        try:
            with submission_slot if submission_slot is not None else nullcontext():
                if receipt['state'] != 'staged' or receipt['template_version'] not in self.compatible_versions:
                    raise ValueError('Unexpected Omni dispatch state')
                graph = read_json(scope / 'graph.json')
                digest = sha256(json.dumps(graph, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                if digest != receipt['graph_sha256']:
                    raise ValueError('Omni execution graph changed after staging')
                with self.api.runtime.submitting(task_id, lambda instance: self.api.runtime.admission_ready(instance, None)) as instance:
                    self._require_ready()
                    self._upload_inputs(scope, task_id, receipt['inputs'])
                    self._require_ready()
                    resources.sample(before_submit=True)
                    self._require_dispatch()
                    protect = getattr(self.api.runtime, 'protect_prompt', None)
                    if protect is not None:
                        protect('omni', task_id, task_id, instance)
                    self._set_state(scope, 'dispatching', prompt_id=task_id, service_instance_id=instance)
                    self.api.runtime.ticket(task_id)
                    client_id = register(self.api.data / 'gateway/jobs.sqlite3', task_id, task_id,
                                         instance, graph, client_id=progress_client_id)
                    dispatched = True
                    try:
                        ack = self.client.request('/prompt', 'POST', {'prompt': graph, 'client_id': client_id or task_id, 'prompt_id': task_id}, timeout=12)
                        if ack.get('prompt_id') != task_id or ack.get('node_errors'):
                            raise ValueError('ComfyUI acknowledgment does not identify the original task')
                        self._set_state(scope, 'submitted')
                    except Exception as exc:
                        if isinstance(exc, APIError) and exc.status == 400:
                            self._set_state(scope, 'failed', 'prompt_rejected')
                            return
                        self._set_state(scope, 'unknown', 'submission_uncertain')
            absent_since = time.monotonic()
            while not finished.wait(1):
                try:
                    state = self._poll(scope, task_id)
                    if state['state'] in ('failed', 'collecting'):
                        break
                    if state['state'] == 'running' and not self.windows and sampler.ident is None:
                        sampler.start()
                    if state['state'] in ('running', 'submitted'):
                        absent_since = time.monotonic()
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    pass
                if time.monotonic() - absent_since >= self.api.settings['wait_timeout']:
                    self._set_state(scope, 'unknown', 'backend_status_unavailable')
                    break
        except ExternalGpuBusy as exc:
            self._set_state(scope, 'failed', exc.code)
        except BackendUnavailable as exc:
            wait = isinstance(exc, ThermalPaused) or self.api.settings.get('environment_monitor', {}).get('auto_start')
            if dispatched:
                self._set_state(scope, 'unknown', 'submission_uncertain')
            else:
                self._set_state(scope, 'deferred' if wait else 'failed', getattr(exc, 'code', 'backend_unavailable'))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            self._set_state(scope, 'unknown' if dispatched else 'failed',
                            'submission_uncertain' if dispatched else 'backend_unavailable')
        finally:
            finished.set()
            if sampler.ident is not None:
                sampler.join()
            resources.save(scope)
            self.api.runtime.ticket(task_id, remove=True)

    def status(self, task_id):
        scope = self.scope(task_id)
        receipt = read_json(scope / 'receipt.json')
        if receipt['state'] in ('failed', 'collecting', 'deferred'):
            return receipt
        with (scope / 'worker.lock').open('ab') as owner:
            try:
                flock(owner, LOCK_EX | LOCK_NB)
            except BlockingIOError:
                return receipt
            return self._recover(scope, task_id)

    def _recover(self, scope, task_id):
        state = self._poll(scope, task_id)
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
                width = receipt.get('width', default_dimensions[0])
                height = receipt.get('height', default_dimensions[1])
                options = {'require_audio': receipt.get('require_audio', False), 'frames': receipt.get('frames')}
                if self.windows:
                    options['ffprobe'] = self.api.settings['omni'].get('ffprobe_path', 'ffprobe.exe')
                    comfy_python = None
                else:
                    comfy_dir, _, _ = service_paths(self.api.root, self.api.settings)
                    comfy_python = comfy_dir / '.venv/bin/python'
                verify_mp4(temporary, comfy_python, width, height, **options)
                os.replace(temporary, result)
            finally:
                temporary.unlink(missing_ok=True)
        with result.open('rb') as stream:
            return {'bytes': result.stat().st_size, 'sha256': file_digest(stream, 'sha256').hexdigest()}


def main(runner_type=OmniRunner):
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--submission-fd', type=int)
    parser.add_argument('--progress-client-id')
    parser.add_argument('task_id')
    args = parser.parse_args()
    slot = os.fdopen(args.submission_fd, 'ab') if args.submission_fd is not None else nullcontext()
    with slot:
        runner_type(WorkflowAPI(args.root, base_url=args.base_url)).worker(args.task_id, slot,
                                                                          progress_client_id=args.progress_client_id)


if __name__ == '__main__':
    main()
