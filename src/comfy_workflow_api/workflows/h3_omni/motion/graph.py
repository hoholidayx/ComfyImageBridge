"""Compile the four tested Motion Context variants over the pinned Omni hybrid graph."""

from ....storage import is_job_id
from ...video.images import decode_pictures, max_source_bytes
from ...video.timing import delivery_frames, render_frames, frame_start
from ..compiler import validate_input_path
from ..inputs import guide_fields, guide_images, output_intent, max_references
from ..multiref import compile_graph
from . import CONTEXT, DROP, NAMESPACE


def normalize(data):
    if not isinstance(data, dict) or not isinstance(data.get('continuation'), dict):
        raise ValueError('Motion requires a continuation object')
    c = data['continuation']
    action = c.get('action')
    if action == 'finalize':
        ids = c.get('segment_ids')
        if (
            set(data) != {'continuation'}
            or set(c) != {'action', 'chain_id', 'segment_ids'}
            or not is_job_id(c['chain_id'])
            or not isinstance(ids, list)
            or not ids
            or not all(is_job_id(x) for x in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ValueError('Expected chain_id and a nonempty ordered list of distinct segment_ids')
        return {'continuation': c}, {}
    if (
        set(data)
        - {
            'prompt',
            'continuation',
            *guide_fields,
            'reference_images',
            'keyframes',
            'resolution',
            'aspect_ratio',
            'duration',
            'frames',
        }
        or not isinstance(data.get('prompt'), str)
        or not 0 < len(data['prompt'].strip()) <= 8000
    ):
        raise ValueError('Motion requires a prompt and accepts PNGs only. Omit audio and retake.')
    photos = guide_images(data)
    if action == 'start':
        if c.get('last_clip') is False:
            c = {k: v for k, v in c.items() if k != 'last_clip'}
        if set(c) != {'action'}:
            raise ValueError('Start with continuation.action=start only')
    elif action == 'extend':
        if (
            set(c) - {'action', 'chain_id', 'parent_segment_id', 'last_clip'}
            or not all(is_job_id(c.get(k)) for k in ('chain_id', 'parent_segment_id'))
            or type(c.get('last_clip', False)) is not bool
            or 'first_frame' in data
            or 'aspect_ratio' in data
        ):
            raise ValueError(
                'Extend with chain_id, parent_segment_id and optional last_clip. Omit first_frame and aspect_ratio.'
            )
        c = {'last_clip': False, **c}
    else:
        raise ValueError('Expected continuation.action=start or extend')
    refs = data.get('reference_images', [])
    if not isinstance(refs, list) or len(refs) > max_references:
        raise ValueError(f'Expected at most {max_references} ordered PNG references')
    photos.update((f'reference_png_{i}', item) for i, item in enumerate(refs))
    intent = {'prompt': data['prompt'].strip(), 'continuation': c, **output_intent(data, True)}
    keys = data.get('keyframes', [])
    if not isinstance(keys, list):
        raise ValueError('keyframes must be an array of {frame, image}')
    if keys:
        delivered = lengths(intent)[1]
        anchors = {}
        for item in keys:
            if not isinstance(item, dict) or set(item) != {'frame', 'image'}:
                raise ValueError('Each keyframe requires frame and image')
            frame = item['frame']
            if type(frame) is not int or not 1 <= frame <= delivered:
                raise ValueError(f'keyframes.frame must be an integer in 1..{delivered} of this delivered segment')
            if (frame in anchors or (frame == 1 and 'first_png' in photos)
                    or (frame == delivered and 'last_png' in photos)):
                raise ValueError(f'Duplicate guide at frame {frame}. Supply one image per delivered frame.')
            anchors[frame] = item['image']
        intent['keyframes'] = sorted(anchors)
        for frame in intent['keyframes']:
            photos[f'keyframe_png_{frame}'] = anchors[frame]
    if action == 'start' and not photos:
        raise ValueError('Start with reference_images, first_frame, last_frame or keyframes')
    return intent, decode_pictures(photos, max_source_bytes, max_source_bytes) if photos else {}


def tail_drop(continuation):
    return 0 if continuation.get('last_clip') else DROP


def lengths(intent):
    c = intent['continuation']
    follow = c['action'] == 'extend'
    head = CONTEXT if follow else 0
    tail = tail_drop(c)
    # Follow-up clips lose the leading 5-frame grid offset as part of the 22-frame hold.
    requested = delivery_frames(intent) - (frame_start if follow else 0)
    # The next parent must contain the context after Geiru drop. The node also
    # requires the held AV span (22 + 17) to be strictly shorter than half the sample.
    minimum = render_frames(2 * (CONTEXT + DROP) + 1) if follow else CONTEXT + DROP
    raw = max(minimum, requested + head + tail)
    return raw, raw - head - tail


def compile_motion(job, payload, paths):
    task = job['task_id']
    prep = payload['preparation']
    refs = [paths[f'reference_png_{i}'] for i in range(payload['reference_count'])]
    graph = compile_graph(
        task,
        payload['prompt'],
        job['seed'],
        paths.get('first_png'),
        paths.get('last_png'),
        refs,
        resolution=payload['resolution'],
        length=prep['sampling_frames'],
        render_resolution=prep['render_resolution'],
    )
    if 'last_png' in paths:
        # AddGuide counts backwards from the raw sample, before MotionTrim removes the tail.
        graph['1101']['inputs']['frame_idx'] = -1 - tail_drop(payload['continuation'])
    # Insert ordered anchors before the optional tail. MotionTrim removes the held head.
    target = graph['1101' if 'last_png' in paths else '126']['inputs']
    link = 'positive' if 'last_png' in paths else 'conditioning'
    offset = CONTEXT if payload['continuation']['action'] == 'extend' else 0
    for frame in payload.get('keyframes', []):
        path = paths[f'keyframe_png_{frame}']
        validate_input_path(path, '.png')
        loader, guide = str(3000 + frame), str(4000 + frame)
        graph[loader] = {'class_type': 'LoadImage', 'inputs': {'image': path}}
        graph[guide] = {
            'class_type': 'MiniMaxH3AddGuide',
            'inputs': dict(positive=target[link], image=[loader, 0], latent=['136', 1],
                           vae=['119', 0], frame_idx=offset + frame - 1),
        }
        target[link] = [guide, 0]
    root = f'{NAMESPACE}/{task}'
    graph['92']['inputs']['filename_prefix'] = f'{root}/clip'
    video = graph['130']['inputs']
    del graph['121'], video['audio']
    guider = graph['126']['inputs']
    motion = dict(
        conditioning=guider['conditioning'],
        latent=['136', 1],
        context_length=str(CONTEXT),
        audio_context_length=0,
        geiru_drop=True,
        sound_release=12,
    )
    if payload['continuation']['action'] == 'extend':
        graph['2001'] = {
            'class_type': 'MiniMaxH3MotionContextLoadLatent',
            'inputs': {'latent_path': f'{root}/parent', 'clip_index': 1},
        }
        motion['context_latent'] = ['2001', 0]
    graph['2000'] = {'class_type': 'MiniMaxH3MotionContext', 'inputs': motion}
    guider['conditioning'] = ['2000', 0]
    graph['125']['inputs']['latent_image'] = ['2000', 2]
    graph['2002'] = {
        'class_type': 'MiniMaxH3MotionContextSaveLatent',
        'inputs': {
            'latent': ['125', 0],
            'filename_prefix': f'{root}/latent/clip',
            'clip_index': 1,
            'pin_frames': ['2000', 1],
            'geiru_drop': ['2000', 3],
        },
    }
    graph['2003'] = {
        'class_type': 'MiniMaxH3MotionContextTrim',
        'inputs': {
            'images': ['122', 0],
            'trim_frames': ['2000', 1],
            'geiru_drop': ['2000', 3],
            'last_clip': payload['continuation'].get('last_clip', False),
            'fps': float(prep['fps']),
        },
    }
    if '1160' in graph:
        graph['1160']['inputs']['image'] = ['2003', 0]
    else:
        video['images'] = ['2003', 0]
    return graph
