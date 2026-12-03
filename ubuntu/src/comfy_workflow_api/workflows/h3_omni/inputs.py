"""Normalize H3 guides and references before dispatch."""
import base64
from io import BytesIO
from math import sqrt
import re

from PIL import Image, ImageOps

from ...client import png_size
from ...media_input import decode_pngs, validate_png
from .compiler import normalize_resolution
from .reference_media import max_audio_bytes, max_video_bytes, verify_reference_wav


max_png_bytes = 16 * 1024**2
max_input_bytes = 32 * 1024**2
# Base64 of this many bytes fills the native HTTP body's independent 48 MiB limit.
max_source_bytes = 36 * 1024**2
max_image_side = 8192
max_image_pixels = 32_000_000
max_working_image_side = 2048
max_references = 9
guide_fields = {'first_frame': 'first_png', 'last_frame': 'last_png'}


def decode_omni_pngs(images, *, max_total_bytes=max_input_bytes, max_image_bytes=max_png_bytes):
    return decode_pngs(images, max_image_bytes=max_image_bytes, max_total_bytes=max_total_bytes,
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


def scaled_size(size, scale):
    return tuple(max(1, int(side * scale)) for side in size)


def fit_png(data, original, size, byte_limit):
    if size == original and len(data) <= byte_limit:
        return data, size
    validate_png(data, max_side=max_image_side, max_pixels=max_image_pixels)
    with Image.open(BytesIO(data), formats=['PNG']) as image:
        ImageOps.exif_transpose(image, in_place=True)
        if image.size != original:
            size = size[::-1]
        with image.convert('RGBA' if 'A' in image.getbands() or 'transparency' in image.info else 'RGB') as source:
            while True:
                with source.resize(size, Image.Resampling.LANCZOS) as scaled, BytesIO() as encoded:
                    scaled.save(encoded, format='PNG')
                    if encoded.tell() <= byte_limit:
                        return encoded.getvalue(), size
                if size == (1, 1):
                    raise ValueError('H3 Omni PNG could not be compressed within the byte budget')
                size = scaled_size(size, 0.75)


def prepare_omni_pngs(inputs, pixel_budget):
    original = {role: png_size(data) for role, data in inputs.items()}
    sizes = {}
    for role, (width, height) in original.items():
        long_side = max(width, height)
        capped_side = min(long_side, max_working_image_side)
        sizes[role] = (max(1, width * capped_side // long_side), max(1, height * capped_side // long_side))
    if pixel_budget < len(sizes):
        raise ValueError('H3 Omni image pixel budget is smaller than the number of input slots')
    pixels = sum(width * height for width, height in sizes.values())
    if pixels > pixel_budget:
        scale = sqrt(pixel_budget / pixels)
        targets = {role: scaled_size(size, scale) for role, size in sizes.items()}
        while sum(width * height for width, height in targets.values()) > pixel_budget:
            scale *= 0.9
            targets = {role: scaled_size(size, scale) for role, size in sizes.items()}
        sizes = targets
    prepared = {role: fit_png(data, original[role], sizes[role], max_png_bytes) for role, data in inputs.items()}
    if sum(len(data) for data, _ in prepared.values()) > max_input_bytes:
        share = max_input_bytes // len(prepared)
        prepared = {role: fit_png(data, size, size, share) for role, (data, size) in prepared.items()}
    warnings = [
        {'code': 'image_resized', 'slot': role, 'from': '{}x{}'.format(*original[role]), 'to': '{}x{}'.format(*size)}
        for role, (data, size) in prepared.items() if data != inputs[role]
    ]
    return {role: data for role, (data, _) in prepared.items()}, warnings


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
    if not isinstance(payload, dict) or 'prompt' not in payload or payload.keys() - guide_fields.keys() - {'prompt', 'resolution'}:
        raise ValueError('Expected prompt and one or both frame guides')
    if not isinstance(payload['prompt'], str):
        raise ValueError('Expected a text prompt')
    prompt = payload['prompt'].strip()
    if not 0 < len(prompt) <= 8000 or any(
        value.lstrip('0') != '1' for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)
    ):
        raise ValueError('H3 Omni requires a prompt up to 8000 characters with at most <Picture 1>')
    normalized = {'prompt': prompt, **normalize_resolution(payload)}
    pictures = guide_images(payload)
    return normalized, decode_pictures(pictures, max_source_bytes, max_source_bytes)


def guide_images(payload, *, require_both=False):
    images = {role: payload[key] for key, role in guide_fields.items() if key in payload}
    if not images or (require_both and len(images) != 2):
        raise ValueError('H3 Omni audio and video references require both frame guides' if require_both
                         else 'H3 Omni requires a first frame or a last frame')
    return images


def decode_pictures(pictures, total_bytes, image_bytes):
    if not all(isinstance(image, str) for image in pictures.values()):
        raise ValueError('Expected base64 PNG guides and references')
    decoded = decode_omni_pngs(pictures.values(), max_total_bytes=total_bytes, max_image_bytes=image_bytes)
    return dict(zip(pictures, decoded, strict=True))


def normalize_multiref(payload):
    required = {'prompt', 'reference_images'}
    optional = {'resolution', 'reference_videos', 'reference_audios', *guide_fields}
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - optional:
        raise ValueError('Expected prompt, frame guides and reference_images')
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
    pictures = guide_images(payload, require_both=video is not None or audio is not None)
    pictures.update((f'reference_png_{index}', image) for index, image in enumerate(references))
    normalized = {'prompt': prompt, 'reference_count': len(references), **normalize_resolution(payload)}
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
