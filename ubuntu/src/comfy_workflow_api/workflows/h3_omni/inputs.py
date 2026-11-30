"""Normalize H3 guides and optional ordered references before dispatch."""
import re

from ...media_input import decode_pngs
from .compiler import normalize_resolution


max_png_bytes = 16 * 1024**2
max_image_side = 8192
max_image_pixels = 32_000_000
max_references = 9


def decode_omni_pngs(images):
    return decode_pngs(images, max_image_bytes=max_png_bytes, max_total_bytes=2 * max_png_bytes,
                       max_side=max_image_side, max_pixels=max_image_pixels)


def validate_references(prompt, count):
    if not 1 <= count <= max_references:
        raise ValueError('H3 Omni Hybrid requires 1–9 ordered reference images')
    pictures = {str(index) for index in range(1, count + 1)}
    if any(value.lstrip('0') not in pictures for value in re.findall(r'<Picture\s+(\d+)>', prompt, re.I)):
        raise ValueError(f'H3 Omni Hybrid provides <Picture 1> through <Picture {count}>')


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
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - {'resolution'}:
        raise ValueError('Expected prompt, first_frame, last_frame and reference_images')
    prompt = payload['prompt']
    references = payload['reference_images']
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        raise ValueError('H3 Omni Hybrid requires a prompt up to 8000 characters')
    if not isinstance(references, list):
        raise ValueError('Expected an ordered array of PNG references')
    prompt = prompt.strip()
    validate_references(prompt, len(references))
    images = (payload['first_frame'], payload['last_frame'], *references)
    if not all(isinstance(image, str) for image in images):
        raise ValueError('Expected base64 PNG guides and references')
    normalized = {'prompt': prompt, 'reference_count': len(references), **normalize_resolution(payload)}
    first, last, *decoded = decode_omni_pngs(images)
    inputs = {'first_png': first, 'last_png': last}
    inputs.update((f'reference_png_{index}', data) for index, data in enumerate(decoded))
    return normalized, inputs
