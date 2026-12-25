"""Validate bounded PNG input for the native video and image adapters."""
import base64
from io import BytesIO
import struct
import zlib

from PIL import Image

from .client import png_size


_INVALID_IMAGE = (OSError, ValueError, SyntaxError, EOFError, struct.error, zlib.error,
                  Image.DecompressionBombError)


def _check_dimensions(size, max_side, max_pixels):
    width, height = size
    if not (0 < width <= max_side and 0 < height <= max_side and width * height <= max_pixels):
        raise ValueError('Reference image dimensions exceed the input size limit')


def _verify_png(data, max_side, max_pixels):
    _check_dimensions(png_size(data), max_side, max_pixels)
    with Image.open(BytesIO(data), formats=['PNG']) as image:
        if image.is_animated:
            raise ValueError('Animated PNG is unsupported')
        image.verify()
    with Image.open(BytesIO(data), formats=['PNG']) as image:
        image.load()


def validate_png(data, *, max_side, max_pixels, header_only=False):
    """Check a bounded PNG header, with optional verification and full decoding."""
    try:
        if header_only:
            _check_dimensions(png_size(data), max_side, max_pixels)
        else:
            _verify_png(data, max_side, max_pixels)
    except _INVALID_IMAGE as exc:
        raise ValueError('Reference image must be a valid, bounded PNG') from exc


def oriented_png_size(data):
    try:
        with Image.open(BytesIO(data), formats=['PNG']) as image:
            size = image.size
            return size[::-1] if image.getexif().get(274) in (5, 6, 7, 8) else size
    except _INVALID_IMAGE as exc:
        raise ValueError('Reference image must be a valid, bounded PNG') from exc


def decode_pngs(images, *, max_image_bytes, max_total_bytes, max_side, max_pixels, header_only=False):
    decoded = []
    remaining = max_total_bytes
    for encoded in images:
        limit = min(max_image_bytes, remaining)
        if len(encoded) > 4 * ((limit + 2) // 3):
            raise ValueError('PNG payload exceeds the input size limit')
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise ValueError('Each reference image must be base64 PNG') from exc
        if len(data) > limit:
            raise ValueError('PNG payload exceeds the input size limit')
        validate_png(data, max_side=max_side, max_pixels=max_pixels, header_only=header_only)
        decoded.append(data)
        remaining -= len(data)
    return tuple(decoded)
