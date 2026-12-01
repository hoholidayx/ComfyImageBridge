"""Normalize H3 guides and references before dispatch."""
import base64
import re

from ...client import png_size
from ...media_input import decode_pngs, validate_png
from .compiler import normalize_resolution
from .reference_media import max_audio_bytes, max_video_bytes, verify_reference_wav


max_png_bytes = 16 * 1024**2
max_input_bytes = 32 * 1024**2
max_image_side = 8192
max_image_pixels = 32_000_000
max_references = 9


def decode_omni_pngs(images, *, max_total_bytes=max_input_bytes):
    return decode_pngs(images, max_image_bytes=max_png_bytes, max_total_bytes=max_total_bytes,
                       max_side=max_image_side, max_pixels=max_image_pixels, header_only=True)


def validate_omni_pngs(inputs, pixel_budget):
    """Count request slots before fully decoding any of their PNGs."""
    pictures = [data for role, data in inputs.items()
                if role in ('first_png', 'last_png') or role.startswith('reference_png_')]
    pixels = sum(width * height for width, height in map(png_size, pictures))
    if pixels > pixel_budget:
        raise ValueError(f'H3 Omni PNG inputs total {pixels} pixels, exceeding the {pixel_budget} pixel limit')
    for data in pictures:
        validate_png(data, max_side=max_image_side, max_pixels=max_image_pixels)


def validate_references(prompt, count, *, has_video=False, has_audio=False):
    if not 1 <= count <= max_references:
        raise ValueError('H3 Omni Hybrid requires 1–9 ordered reference images')
    pictures = {str(index) for index in range(1, count + 1)}
    if any(value.lstrip('0') not in pictures for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)):
        raise ValueError(f'H3 Omni Hybrid provides <Picture 1> through <Picture {count}>')
    if has_video or has_audio:
        if count != 1:
            raise ValueError('H3 Omni audio and video references require exactly one reference image')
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


def normalize_guides(payload):
    required = {'prompt', 'first_frame', 'last_frame'}
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - {'resolution'}:
        raise ValueError('Expected prompt, first_frame and last_frame')
    if not all(isinstance(payload[key], str) for key in required):
        raise ValueError('Expected text and two base64 PNGs')
    prompt = payload['prompt'].strip()
    if not 0 < len(prompt) <= 8000 or any(
        value.lstrip('0') != '1' for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)
    ):
        raise ValueError('H3 Omni requires a prompt up to 8000 characters with at most <Picture 1>')
    normalized = {'prompt': prompt, **normalize_resolution(payload)}
    first, last = decode_omni_pngs((payload['first_frame'], payload['last_frame']))
    return normalized, {'first_png': first, 'last_png': last}


def normalize_multiref(payload):
    required = {'prompt', 'first_frame', 'last_frame', 'reference_images'}
    optional = {'resolution', 'reference_videos', 'reference_audios'}
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - optional:
        raise ValueError('Expected prompt, first_frame, last_frame and reference_images')
    prompt = payload['prompt']
    references = payload['reference_images']
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        raise ValueError('H3 Omni Hybrid requires a prompt up to 8000 characters')
    if not isinstance(references, list):
        raise ValueError('Expected an ordered array of PNG references')
    prompt = prompt.strip()
    video = decode_media_reference(payload.get('reference_videos', []), 'MP4', max_video_bytes)
    audio = decode_media_reference(payload.get('reference_audios', []), 'WAV', max_audio_bytes)
    validate_references(prompt, len(references), has_video=video is not None, has_audio=audio is not None)
    images = (payload['first_frame'], payload['last_frame'], *references)
    if not all(isinstance(image, str) for image in images):
        raise ValueError('Expected base64 PNG guides and references')
    normalized = {'prompt': prompt, 'reference_count': len(references), **normalize_resolution(payload)}
    inputs = {}
    if video is not None:
        normalized['has_video_reference'] = True
        inputs['reference_mp4'] = video
    if audio is not None:
        verify_reference_wav(audio)
        normalized['has_audio_reference'] = True
        inputs['reference_wav'] = audio
    remaining = max_input_bytes - sum(map(len, inputs.values()))
    first, last, *decoded = decode_omni_pngs(images, max_total_bytes=remaining)
    inputs.update(first_png=first, last_png=last)
    inputs.update((f'reference_png_{index}', data) for index, data in enumerate(decoded))
    return normalized, inputs
