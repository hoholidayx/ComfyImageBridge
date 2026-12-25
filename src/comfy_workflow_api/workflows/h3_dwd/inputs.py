"""Validate frame guides and sizing intent for H3 DWD."""
from math import gcd
import re

from ...backend import WorkflowRejected
from ..video.graph import parse_resolution
from ..video.images import decode_pictures, max_source_bytes
from .compiler import guide_fields


def normalize(payload):
    if not isinstance(payload, dict):
        raise ValueError('Expected an H3 DWD request object')
    accepted = {'prompt', 'resolution', 'aspect_ratio', 'generate_audio', *guide_fields}
    if payload.keys() - accepted or not payload.keys() & guide_fields.keys():
        raise ValueError('H3 DWD accepts one or both PNG frame guides, first_frame and last_frame')
    generate_audio = payload.get('generate_audio', True)
    if type(generate_audio) is not bool:
        raise ValueError('H3 DWD generate_audio must be a boolean')
    prompt = payload.get('prompt')
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        raise ValueError('H3 DWD requires a text prompt up to 8000 characters')
    output = {'prompt': prompt.strip(), 'generate_audio': generate_audio}
    if 'resolution' in payload:
        output['resolution'] = '{}x{}'.format(*parse_resolution(payload['resolution']))
    elif 'aspect_ratio' in payload:
        ratio = payload['aspect_ratio']
        if not isinstance(ratio, str) or not re.fullmatch(r'[1-9][0-9]{0,3}:[1-9][0-9]{0,3}', ratio):
            raise ValueError('H3 DWD aspect_ratio must be two positive integers, such as 9:16')
        width, height = map(int, ratio.split(':'))
        divisor = gcd(width, height)
        output['aspect_ratio'] = f'{width // divisor}:{height // divisor}'
    pictures = {role: payload[field] for field, role in guide_fields.items() if field in payload}
    return output, decode_pictures(pictures, max_source_bytes, max_source_bytes)


def unsupported_resolution(requested, resolutions):
    return WorkflowRejected('resolution_unavailable', f'H3 DWD has no measured profile for {requested}',
                            details={'available_resolutions': list(resolutions)})
