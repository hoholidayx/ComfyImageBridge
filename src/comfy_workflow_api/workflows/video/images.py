"""PNG decoding and proportional resizing for video task copies."""
from io import BytesIO
from math import sqrt

from PIL import Image, ImageOps

from ...client import png_size
from ...media_input import decode_pngs, validate_png


max_png_bytes = 16 * 1024**2
max_input_bytes = 32 * 1024**2
# Base64 of this many bytes fills the native HTTP body's independent 48 MiB limit.
max_source_bytes = 36 * 1024**2
max_image_side = 8192
max_image_pixels = 32_000_000
max_working_image_side = 2048


def decode_video_pngs(images, *, max_total_bytes=max_input_bytes, max_image_bytes=max_png_bytes):
    return decode_pngs(images, max_image_bytes=max_image_bytes, max_total_bytes=max_total_bytes,
                       max_side=max_image_side, max_pixels=max_image_pixels, header_only=True)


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
                    raise ValueError('Video PNG could not be compressed within the byte budget')
                size = scaled_size(size, 0.75)


def prepare_video_pngs(inputs, pixel_budget, *, explain=False):
    original = {role: png_size(data) for role, data in inputs.items()}
    sizes = {}
    for role, (width, height) in original.items():
        long_side = max(width, height)
        capped_side = min(long_side, max_working_image_side)
        sizes[role] = (max(1, width * capped_side // long_side), max(1, height * capped_side // long_side))
    if pixel_budget < len(sizes):
        raise ValueError('Video image pixel budget is smaller than the number of input slots')
    pixels = sum(width * height for width, height in sizes.values())
    if pixels > pixel_budget:
        scale = sqrt(pixel_budget / pixels)
        targets = {role: scaled_size(size, scale) for role, size in sizes.items()}
        while sum(width * height for width, height in targets.values()) > pixel_budget:
            scale *= 0.9
            targets = {role: scaled_size(size, scale) for role, size in sizes.items()}
        sizes = targets
    prepared = {role: fit_png(data, original[role], sizes[role], max_png_bytes) for role, data in inputs.items()}
    byte_limited = {role for role, (_, size) in prepared.items()
                    if len(inputs[role]) > max_png_bytes or size not in (sizes[role], sizes[role][::-1])}
    if sum(len(data) for data, _ in prepared.values()) > max_input_bytes:
        share = max_input_bytes // len(prepared)
        byte_limited.update(role for role, (data, _) in prepared.items() if len(data) > share)
        prepared = {role: fit_png(data, size, size, share) for role, (data, size) in prepared.items()}
    warnings = [
        {'code': 'image_resized', 'slot': role, 'from': '{}x{}'.format(*original[role]), 'to': '{}x{}'.format(*size)}
        for role, (data, size) in prepared.items() if data != inputs[role]
    ]
    if explain:
        for warning in warnings:
            role = warning['slot']
            reason = []
            if max(original[role]) > max_working_image_side:
                reason.append('image_long_edge')
            if pixels > pixel_budget:
                reason.append('prepared_pixels')
            if role in byte_limited:
                reason.append('encoded_bytes')
            warning['reasons'] = reason or ['image_orientation_or_encoding']
    return {role: data for role, (data, _) in prepared.items()}, warnings


def decode_pictures(pictures, total_bytes, image_bytes):
    if not all(isinstance(image, str) for image in pictures.values()):
        raise ValueError('Expected base64 PNG guides and references')
    decoded = decode_video_pngs(pictures.values(), max_total_bytes=total_bytes, max_image_bytes=image_bytes)
    return dict(zip(pictures, decoded, strict=True))
