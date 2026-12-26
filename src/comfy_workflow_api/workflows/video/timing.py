"""H3 uses a 17k+5 frame grid internally. Keep requested frames separate from actual MP4 length."""
from math import ceil

fps = 24
default_frames = 124
frame_start = 5
frame_step = 17
max_duration = 10
max_frames = max_duration * fps


def normalize_timing(payload):
    if 'duration' in payload:
        if 'frames' in payload:
            raise ValueError('Supply duration or frames, not both')
        seconds = payload['duration']
        if type(seconds) not in (float, int) or not 0 < seconds <= max_duration:
            raise ValueError(f'duration must be positive and at most {max_duration} seconds')
        frames = ceil(seconds * fps)
    else:
        frames = payload.get('frames', default_frames)
    if type(frames) is not int or not 1 <= frames <= max_frames:
        raise ValueError(f'frames must be an integer in 1..{max_frames}')
    # Keep the fingerprint of old requests and canonicalize equivalent time units.
    return {} if frames == default_frames else {'frames': frames}


def render_frames(frames):
    return frames + (frame_start - frames) % frame_step


def valid_calibration_frames(count):
    return type(count) is int and frame_start <= count <= render_frames(max_frames) and render_frames(count) == count


def delivery_frames(payload):
    return render_frames(payload.get('frames', default_frames))


def timing_receipt(payload):
    count = delivery_frames(payload)
    return {'requested_frames': payload.get('frames', default_frames), 'frames': count, 'fps': fps,
            'duration': count / fps}


def timing_capabilities():
    return {'frames': default_frames, 'fps': fps, 'max_frames': max_frames, 'max_duration': max_duration,
            'frame_grid': {'start': frame_start, 'step': frame_step, 'round': 'up', 'max_output_frames': render_frames(max_frames)}}
