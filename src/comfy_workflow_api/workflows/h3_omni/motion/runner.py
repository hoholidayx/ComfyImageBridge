"""Windows Motion Context adapter over the native Omni dispatcher."""

import errno
import json
from pathlib import Path
import shutil
import subprocess
from threading import Thread
import time
import uuid

from ....backend import WorkflowRejected
from ....storage import read_json, try_file_lock
from ...video.graph import parse_resolution
from ...video.timing import default_frames, fps
from ..compiler import snapshot
from ..inputs import max_references, validate_references
from ..runner import OmniRunner
from . import CONTEXT, DROP, NAMESPACE, NODE_REVISION, WORKFLOW, chains, files, finalize, graph


class MotionRunner(OmniRunner):
    workflow = WORKFLOW
    compiler_revision = 1
    input_namespace = 'comfy-bridge-motion'
    output_namespace = NAMESPACE
    normalize = staticmethod(graph.normalize)
    compile_task = staticmethod(graph.compile_motion)
    legacy_payload = None

    def __init__(self, api):
        super().__init__(api)
        omni = api.settings['omni']
        cfg = omni['motion']
        self.idle_seconds = cfg.get('idle_seconds', 7 * 86400)
        self.comfy = Path(cfg['output_dir'])
        self.models = Path(cfg['models_dir'])
        self.ffprobe = api.settings.get('video', {}).get('ffprobe_path', omni.get('ffprobe_path', 'ffprobe'))
        self.ffmpeg = cfg.get(
            'ffmpeg_path', str(Path(self.ffprobe).with_name('ffmpeg' + Path(self.ffprobe).suffix))
        )
        self.version += ':motion:' + NODE_REVISION
        self.verification = {'state': 'unchecked'}
        self.local = None

    def weights(self):
        graph_data = snapshot()[1]
        result = {}
        for node, category, key in [
            ('127', 'diffusion_models', 'unet_name'),
            ('128', 'text_encoders', 'clip_name'),
            ('119', 'vae', 'vae_name'),
            ('120', 'vae', 'vae_name'),
        ]:
            name = graph_data[node]['inputs'][key]
            info = (self.models / category / name).stat()
            result[node] = [name, info.st_size, info.st_mtime_ns]
        return result

    def capabilities(self):
        defaults = [
            graph.lengths({'continuation': c})[1]
            for c in ({'action': 'start'}, {'action': 'extend'}, {'action': 'extend', 'last_clip': True})
        ]
        return {
            'enabled': True,
            'max_reference_images': max_references,
            'size': 'inherit on extend',
            'timing': 'per segment, before context trim',
            'workflow': self.workflow,
            'node_check': self.verification,
            'start': 'Supply reference_images, first_frame, last_frame or keyframes, alone or combined',
            'keyframes': 'Array of {frame, image}. One-based positions in the delivered segment, one guide per frame.',
            'last_frame': 'optional on each segment; targets the last delivered frame after trim',
            'extend': 'chain_id and parent_segment_id, inherit size, optionally replace references or add last_frame; omit first_frame',
            'finalize': 'video_finalize with the full ordered path ending in last_clip=true',
            'context_frames': CONTEXT,
            'geiru_drop_frames': DROP,
            'output_audio': 'silent',
            'idle_seconds': self.idle_seconds,
            'fps': fps,
            'default_segment_frames': defaults,
        }

    def check_graph(self, graph_data):
        try:
            super().check_graph(graph_data)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            self.verification = {'state': 'failed', 'at': time.time()}
            raise WorkflowRejected(
                'motion_nodes_unavailable', 'Check Motion Context nodes and Omni weights'
            ) from exc
        self.verification = {'state': 'passed', 'at': time.time(), 'load_checked': '2001' in graph_data}

    def parent(self, payload):
        c = payload['continuation']
        base = files.folder(self.api.data, c['chain_id'], c['parent_segment_id'])
        doc = files.manifest(base)
        if (
            doc['version'] != self.version
            or doc['weights'] != payload['weights']
            or doc['fps'] != fps
            or doc['context'] != CONTEXT
            or doc['drop'] != DROP
            or payload.get('resolution', doc['actual_resolution']) != doc['actual_resolution']
        ):
            raise WorkflowRejected('parent_incompatible', 'Parent model, VAE, geometry or version differs')
        path = base / 'av.safetensors'
        files.validate_av(path, doc['preparation'], doc['parent_segment_id'] is not None)
        if files.digest(path) != doc['latent_sha256']:
            raise ValueError('Modified latent')
        return base, doc

    def prepare_submission(self, payload, inputs):
        c = payload['continuation']
        if c['action'] == 'start':
            c = {**c, 'chain_id': str(uuid.uuid4())}
            payload = {**payload, 'continuation': c}
        else:
            with self.store.transaction() as db:
                db.execute('BEGIN')
                chains.check(db, c)
        if not all(shutil.which(str(tool)) for tool in (self.ffmpeg, self.ffprobe)):
            raise WorkflowRejected('motion_tools_unavailable', 'Configure FFmpeg and ffprobe on the Bridge')
        try:
            if c['action'] == 'finalize':
                return {**payload, 'preparation': finalize.prepare(self.api.data, c)}, {}
            payload = {**payload, 'weights': self.weights()}
            if c['action'] == 'extend':
                base, parent = self.parent(payload)
                payload['resolution'] = parent['actual_resolution']
                if 'reference_png_0' not in inputs:
                    for i, ref in enumerate(files.references(base, parent)):
                        inputs[f'reference_png_{i}'] = ref.read_bytes()
            elif 'reference_png_0' not in inputs:
                # With no explicit references, reuse the first available guide as Picture 1.
                inputs['reference_png_0'] = next(iter(inputs.values()))
        except WorkflowRejected:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            raise WorkflowRejected(
                'motion_dependency_invalid', 'Missing or invalid weights, segment or AV latent'
            ) from exc
        count = sum(slot.startswith('reference_png_') for slot in inputs)
        validate_references(payload['prompt'], count)
        payload['reference_count'] = count
        raw, delivered = graph.lengths(payload)
        # Use the actual sampling length for resource work, then expose the trimmed frame count.
        requested = payload.get('frames', default_frames)
        prepared, _ = super().prepare_submission({**payload, 'frames': raw}, inputs)
        prep = prepared['preparation']
        prep.update(
            requested_frames=requested,
            sampling_frames=raw,
            frames=delivered,
            duration=delivered / fps,
            generate_audio=False,
        )
        if 'keyframes' in payload:
            prep['keyframes'] = payload['keyframes']
        if c['action'] == 'extend' and prep['render_resolution'] != parent['preparation']['render_resolution']:
            raise WorkflowRejected('parent_incompatible', 'Internal render sizes differ')
        return {**payload, 'preparation': prep, 'resolution': prepared['resolution']}, inputs

    @staticmethod
    def status_context(payload):
        prep = payload['preparation']
        width, height = parse_resolution(prep['actual_resolution'])
        return dict(width=width, height=height, frames=prep['frames'], fps=fps, generate_audio=False)

    def audio_policy(self, payload, inputs):
        return {'require_audio': False, 'forbid_audio': True}

    def stage_dir(self, task):
        return files.checked(self.comfy / NAMESPACE / task)

    def start(self, job, payload, inputs, slot):
        try:
            if self.weights() != payload['weights']:
                raise ValueError('Weights changed')
            if payload['continuation']['action'] == 'extend':
                base, _ = self.parent(payload)
                files.copy(
                    base / 'av.safetensors', self.stage_dir(job['task_id']) / 'parent/clip_00001.safetensors'
                )
        except WorkflowRejected:
            raise
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise WorkflowRejected('motion_storage_full', 'No space to stage the selected parent') from exc
            raise WorkflowRejected('motion_dependency_invalid', 'Parent or weights unavailable') from exc
        super().start(job, payload, inputs, slot)

    @staticmethod
    def published(base, path):
        result = files.manifest(base)['result']
        if files.digest(path) != result['sha256']:
            raise ValueError('Published clip changed')
        return result

    def result(self, task_id, receipt):
        with self.store.transaction() as db:
            job = self.store.find(db, task_id)
        payload = json.loads(job['payload'])
        c = payload['continuation']
        path = files.output(self.api.data, task_id, c)
        base = path.parent
        if (base / 'manifest.json').exists():
            # A crash can leave a manifest without the final DB update. Verify all
            # dependencies before making this segment available to other jobs.
            try:
                _, doc = self.parent(
                    {
                        'continuation': dict(chain_id=c['chain_id'], parent_segment_id=task_id),
                        'weights': payload['weights'],
                    }
                )
                if len(list(files.references(base, doc))) != payload['reference_count']:
                    raise ValueError('Incomplete Motion references')
                return self.published(base, path)
            except (FileNotFoundError, KeyError, TypeError, IndexError, AttributeError) as exc:
                raise ValueError('Incomplete Motion segment') from exc
        latent = self.stage_dir(task_id) / 'latent/clip_00001.safetensors'
        try:
            files.validate_av(latent, payload['preparation'], c['action'] == 'extend')
        except (OSError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ValueError('Missing or invalid Motion latent') from exc
        result = super().result(task_id, receipt)
        files.copy(latent, base / 'av.safetensors')
        files.copy(self.result_path(task_id), path)
        refs = []
        graph_data = read_json(self.scope(task_id) / 'graph.json')
        for i in range(payload['reference_count']):
            name = Path(graph_data[str(1000 + i)]['inputs']['image']).name
            source = self.scope(task_id) / name
            if files.digest(source) != Path(name).stem:
                raise ValueError('Reference changed')
            files.copy(source, base / f'ref-{i}.png')
            refs.append(Path(name).stem)
        return files.publish(
            base,
            job,
            payload,
            result,
            references=refs,
            weights=payload['weights'],
            node_revision=NODE_REVISION,
            context=CONTEXT,
            drop=DROP,
            seed=job['seed'],
            prompt=payload['prompt'],
            latent_sha256=files.digest(base / 'av.safetensors'),
        )

    def collect_final(self, job):
        task = job['task_id']

        def run():
            with try_file_lock(self.store.database.parent / 'motion-finalize.lock') as lock:
                if lock is None:
                    return
                try:
                    result = finalize.concatenate(self, job, json.loads(job['payload']))
                except (ValueError, KeyError, IndexError, TypeError, OSError, subprocess.SubprocessError) as exc:
                    full = isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                    self.store.update(
                        task, 'failed', 'motion_storage_full' if full else 'motion_concat_failed', 0, None
                    )
                else:
                    self.store.update(task, 'completed', None, 0, result)

        self.local = Thread(target=run, name=task, daemon=True)
        self.local.start()
