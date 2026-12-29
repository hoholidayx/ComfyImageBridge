"""Lossless local concat. No contact with ComfyUI, including on replay."""

import json
import subprocess

from ....backend import WorkflowRejected
from ...video.graph import parse_resolution
from ...video.timing import fps
from . import files


def selection(data, c):
    for task in c['segment_ids']:
        base = files.folder(data, c['chain_id'], task)
        doc = files.manifest(base)
        clip = files.checked(base / 'clip.mp4')
        if clip.stat().st_size != doc['result']['bytes']:
            raise ValueError('Incomplete segment')
        yield clip, doc


def prepare(data, c):
    clips = list(selection(data, c))
    size = clips[0][1]['actual_resolution']
    if any(doc['actual_resolution'] != size or doc['fps'] != fps or doc['generate_audio'] for _, doc in clips):
        raise WorkflowRejected('incompatible_segments', 'Motion segments must have matching size, fps and tracks')
    frames = sum(doc['frames'] for _, doc in clips)
    return {
        'resource_policy': 1,
        'requested_resolution': size,
        'actual_resolution': size,
        'warnings': [],
        'frames': frames,
        'duration': frames / fps,
        'fps': fps,
        'generate_audio': False,
    }


def run(cmd):
    return subprocess.check_output(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)


def probe(tool, path, prep):
    (stream,) = json.loads(
        run([tool, '-v', 'error', '-show_streams', '-show_data_hash', 'sha256', '-of', 'json', str(path)])
    )['streams']
    if (
        stream['codec_type'] != 'video'
        or int(stream['nb_frames']) != prep['frames']
        or (stream['width'], stream['height']) != parse_resolution(prep['actual_resolution'])
        or stream['avg_frame_rate'] != f'{fps}/1'
    ):
        raise ValueError('Unexpected segment format')
    return tuple(
        stream[k] for k in ('codec_name', 'profile', 'pix_fmt', 'width', 'height', 'time_base', 'extradata_hash')
    )


def concatenate(runner, job, payload):
    c = payload['continuation']
    path = files.output(runner.api.data, job['task_id'], c)
    base = path.parent
    base.mkdir(parents=True, exist_ok=True)
    if (base / 'manifest.json').exists():
        return runner.published(base, path)
    entries = []
    signature = None
    for clip, doc in selection(runner.api.data, c):
        if files.digest(clip) != doc['result']['sha256']:
            raise ValueError('Modified segment')
        fmt = probe(runner.ffprobe, clip, doc)
        if signature is not None and fmt != signature:
            raise ValueError('Segments require transcoding')
        signature = fmt
        # Only server-generated UUIDs reach the list. Override MP4 millisecond rounding.
        entries.extend([f"file '../../segments/{doc['task_id']}/clip.mp4'", f'duration {doc["frames"] / fps:.9f}'])
    listing = files.checked(base / 'concat.txt')
    temp = files.checked(base / 'joining.mp4')
    try:
        listing.write_text('\n'.join(entries) + '\n', encoding='ascii')
        run(
            [
                runner.ffmpeg,
                '-v',
                'error',
                '-xerror',
                '-nostdin',
                '-y',
                '-protocol_whitelist',
                'file',
                '-f',
                'concat',
                '-safe',
                '0',
                '-i',
                str(listing),
                '-c',
                'copy',
                str(temp),
            ]
        )
        prep = payload['preparation']
        if probe(runner.ffprobe, temp, prep) != signature:
            raise ValueError('Final stream mismatch')
        # ffprobe decodes every frame. Check the presentation timeline including all joins.
        times = run(
            [
                runner.ffprobe,
                '-v',
                'error',
                '-select_streams',
                'v:0',
                '-show_entries',
                'frame=best_effort_timestamp_time',
                '-of',
                'json',
                str(temp),
            ]
        )
        frames = json.loads(times)['frames']
        if len(frames) != prep['frames'] or any(
            abs(float(f['best_effort_timestamp_time']) - i / fps) > 0.001 for i, f in enumerate(frames)
        ):
            raise ValueError('Invalid frame count or timing')
        run([runner.ffmpeg, '-v', 'error', '-xerror', '-nostdin', '-i', str(temp), '-f', 'null', '-'])
        temp.replace(path)
        return files.publish(base, job, payload, {'bytes': path.stat().st_size, 'sha256': files.digest(path)})
    finally:
        listing.unlink(missing_ok=True)
        temp.unlink(missing_ok=True)
