"""Normalize H3 guides and references before dispatch."""
import base64
from math import gcd
import re

from ...client import png_size
from ...media_input import validate_png
from ..video.images import (decode_pictures, decode_video_pngs as decode_omni_pngs, max_image_pixels,
                            max_image_side, max_input_bytes, max_png_bytes, max_source_bytes,
                            prepare_video_pngs as prepare_omni_pngs)
from ..video.timing import normalize_timing
from .compiler import normalize_resolution
from .reference_media import max_audio_bytes, max_video_bytes, verify_reference_wav


max_references = 9
guide_fields = {'first_frame': 'first_png', 'last_frame': 'last_png'}


def validate_omni_pngs(inputs, pixel_budget):
    """Count request slots before fully decoding any of their PNGs."""
    pictures = [data for role, data in inputs.items()
                if role in ('first_png', 'last_png') or role.startswith(('reference_png_', 'keyframe_png_'))]
    if pixel_budget is not None:
        pixels = sum(width * height for width, height in map(png_size, pictures))
        if pixels > pixel_budget:
            raise ValueError(f'H3 Omni PNG inputs total {pixels} pixels, exceeding the {pixel_budget} pixel limit')
    for data in pictures:
        validate_png(data, max_side=max_image_side, max_pixels=max_image_pixels)


def validate_references(prompt, count, *, has_video=False, has_audio=False):
    if count > max_references:
        raise ValueError(f'H3 Omni Hybrid supports at most {max_references} reference images')
    if not count and not has_video:
        raise ValueError('H3 Omni Hybrid requires a reference image or a reference video')
    pictures = {str(index) for index in range(1, count + 1)}
    if any(value.lstrip('0') not in pictures for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)):
        raise ValueError(f'H3 Omni Hybrid has {count} reference images for <Picture N>')
    if has_video or has_audio:
        if count > 1:
            raise ValueError('H3 Omni audio and video references support at most one reference image')
        available = {'video': has_video, 'audio': has_audio}
        for kind, number in re.findall(r'<(Video|Audio)\s+(\d+)>', prompt, re.I):
            if not available[kind.lower()] or number.lstrip('0') != '1':
                raise ValueError(f'<{kind.capitalize()} {number}> has no corresponding reference')


def decode_media_reference(items, format_name, max_bytes):
    if not isinstance(items, list) or len(items) > 1 or any(not isinstance(item, str) for item in items):
        raise ValueError(f'Expected an array with at most one base64 {format_name} reference')
    if not items:
        return None
    encoded, = items
    if len(encoded) > 4 * ((max_bytes + 2) // 3):
        raise ValueError(f'{format_name} reference exceeds the input size limit')
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise ValueError(f'Expected base64 {format_name}') from exc
    if not data or len(data) > max_bytes:
        raise ValueError(f'{format_name} reference is empty or exceeds the input size limit')
    return data


def normalize_guides(payload, *, measured=False):
    fields = {'prompt', 'resolution', *guide_fields}
    if measured:
        fields.update(('aspect_ratio', 'duration', 'frames'))
    if not isinstance(payload, dict) or 'prompt' not in payload or payload.keys() - fields:
        raise ValueError('Expected prompt and one or both frame guides')
    if not isinstance(payload['prompt'], str):
        raise ValueError('Expected a text prompt')
    prompt = payload['prompt'].strip()
    if not 0 < len(prompt) <= 8000 or any(
        value.lstrip('0') != '1' for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)
    ):
        raise ValueError('H3 Omni requires a prompt up to 8000 characters with at most <Picture 1>')
    normalized = {'prompt': prompt, **output_intent(payload, measured)}
    pictures = guide_images(payload)
    if not pictures:
        raise ValueError('H3 Omni requires a first frame or a last frame')
    return normalized, decode_pictures(pictures, max_source_bytes, max_source_bytes)


def guide_images(payload):
    return {role: payload[key] for key, role in guide_fields.items() if key in payload}


def normalize_multiref(payload, *, measured=False):
    fields = {'prompt', 'resolution', 'reference_images', 'reference_videos', 'reference_audios', *guide_fields}
    if measured:
        fields.update(('aspect_ratio', 'duration', 'frames'))
    if not isinstance(payload, dict) or 'prompt' not in payload or payload.keys() - fields:
        raise ValueError('Expected prompt and H3 Omni reference inputs')
    prompt = payload['prompt']
    references = payload.get('reference_images', [])
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        raise ValueError('H3 Omni Hybrid requires a prompt up to 8000 characters')
    if not isinstance(references, list):
        raise ValueError('Expected an ordered array of PNG references')
    prompt = prompt.strip()
    video = decode_media_reference(payload.get('reference_videos', []), 'MP4', max_video_bytes)
    audio = decode_media_reference(payload.get('reference_audios', []), 'WAV', max_audio_bytes)
    validate_references(prompt, len(references), has_video=video is not None, has_audio=audio is not None)
    pictures = guide_images(payload)
    pictures.update((f'reference_png_{index}', image) for index, image in enumerate(references))
    normalized = {'prompt': prompt, 'reference_count': len(references),
                  **output_intent(payload, measured and video is None and audio is None)}
    inputs = {}
    if video is not None:
        normalized['has_video_reference'] = True
        inputs['reference_mp4'] = video
    if audio is not None:
        verify_reference_wav(audio)
        normalized['has_audio_reference'] = True
        inputs['reference_wav'] = audio
    if inputs:
        inputs.update(decode_pictures(pictures, max_input_bytes - sum(map(len, inputs.values())), max_png_bytes))
    else:
        inputs = decode_pictures(pictures, max_source_bytes, max_source_bytes)
    return normalized, inputs


def output_intent(payload, measured):
    if not measured and ('duration' in payload or 'frames' in payload):
        raise ValueError('Custom duration requires an image-guided resource profile')
    size = normalize_resolution(payload, preserve_default=measured)
    size.update(normalize_timing(payload))
    if 'aspect_ratio' not in payload or (measured and 'resolution' in size):
        return size
    ratio = payload['aspect_ratio']
    if not measured or not isinstance(ratio, str) or not re.fullmatch(r'[1-9][0-9]{0,3}:[1-9][0-9]{0,3}', ratio):
        raise ValueError('H3 Omni aspect_ratio must be two positive integers, such as 16:9')
    width, height = map(int, ratio.split(':'))
    divisor = gcd(width, height)
    return {**size, 'aspect_ratio': f'{width // divisor}:{height // divisor}'}
