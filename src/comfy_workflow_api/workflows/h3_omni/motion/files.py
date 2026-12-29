"""Disk-only ownership, AV tensor validation and atomic Motion publication."""

from hashlib import file_digest
import json
import math
import os
import shutil

from ....storage import is_job_id, read_json, write_json
from ...video.graph import parse_resolution
from ...video.timing import frame_start, frame_step, fps
from . import DROP, CONTEXT


def checked(path):
    if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise ValueError('Motion paths must not cross links')
    return path


def folder(data, chain, task, final=False):
    if not is_job_id(chain) or not is_job_id(task):
        raise ValueError('Invalid motion identifier')
    return checked(data / 'motion-chains' / chain / ('finals' if final else 'segments') / task)


def output(data, task, continuation):
    final = continuation['action'] == 'finalize'
    base = folder(data, continuation['chain_id'], task, final)
    return checked(base / ('result.mp4' if final else 'clip.mp4'))


def digest(path):
    with checked(path).open('rb') as f:
        return file_digest(f, 'sha256').hexdigest()


def validate_av(path, prep, follow):
    # Shape contract from ComfyUI's H3 temporal_shape and the v1.2.0 SaveLatent node.
    raw = prep['sampling_frames']
    width, height = parse_resolution(prep['render_resolution'])
    expected = {
        'video': [1, 24, 2 + (raw - frame_start) // frame_step * 5, height // 16, width // 16],
        'audio': [1, 32, 2, round(raw / fps * 40)],
    }
    with checked(path).open('rb') as f:
        size = int.from_bytes(f.read(8), 'little')
        if not 0 < size <= 1024**2:
            raise ValueError('Invalid safetensors header')
        header = json.loads(f.read(size))
        meta = header.pop('__metadata__')
        if (
            meta['format'] != 'h3_motion_context_av_v1'
            or int(meta['geiru_drop']) != DROP
            or int(meta['pin_frames']) != (CONTEXT if follow else 0)
            or header.keys() != expected.keys()
        ):
            raise ValueError('Unexpected Motion Context metadata')
        offset = 0
        for key in sorted(header, key=lambda k: header[k]['data_offsets'][0]):
            item = header[key]
            end = offset + math.prod(expected[key]) * 4
            if item['shape'] != expected[key] or item['dtype'] != 'F32' or item['data_offsets'] != [offset, end]:
                raise ValueError('Unexpected AV tensor shape or offsets')
            offset = end
        if f.seek(0, os.SEEK_END) != 8 + size + offset:
            raise ValueError('Incomplete AV latent')


def copy(source, dest):
    checked(dest).parent.mkdir(parents=True, exist_ok=True)
    tmp = checked(dest.with_suffix(dest.suffix + '.part'))
    with checked(source).open('rb') as src, tmp.open('wb') as out:
        shutil.copyfileobj(src, out)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(dest)


def manifest(base):
    doc = read_json(checked(base / 'manifest.json'))
    if doc['task_id'] != base.name or doc['chain_id'] != base.parent.parent.name or doc['format'] != 1:
        raise ValueError('Motion manifest ownership mismatch')
    return doc


def references(base, doc):
    for i, expected in enumerate(doc['references']):
        path = checked(base / f'ref-{i}.png')
        if digest(path) != expected:
            raise ValueError('Modified reference')
        yield path


def publish(base, job, payload, result, **extra):
    prep = payload['preparation']
    c = payload['continuation']
    public = {
        'chain_id': c['chain_id'],
        **{k: prep[k] for k in ('actual_resolution', 'frames', 'duration', 'fps', 'generate_audio')},
    }
    if c['action'] == 'finalize':
        public['segment_ids'] = c['segment_ids']
    else:
        public.update(
            segment_id=job['task_id'],
            parent_segment_id=c.get('parent_segment_id'),
            last_clip=c.get('last_clip', False),
            sampling_frames=prep['sampling_frames'],
        )
    result.update(public)
    write_json(
        base / 'manifest.json',
        dict(
            format=1,
            task_id=job['task_id'],
            workflow=job['workflow'],
            version=job['version'],
            preparation=prep,
            result=result,
            **public,
            **extra,
        ),
    )
    return result
