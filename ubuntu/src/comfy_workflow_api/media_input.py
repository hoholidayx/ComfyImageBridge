"""Validate and normalize bounded image input for the HTTP and MCP adapters."""
import base64
from io import BytesIO
import struct
import zlib

from PIL import Image, ImageOps

from .client import png_size


class MediaLimitError(ValueError):
    """An image exceeds a byte or pixel limit."""


_INVALID_IMAGE = (OSError, ValueError, SyntaxError, EOFError, struct.error, zlib.error,
                  Image.DecompressionBombError)


def _check_dimensions(size, max_side, max_pixels):
    width, height = size
    if not (0 < width <= max_side and 0 < height <= max_side and width * height <= max_pixels):
        raise MediaLimitError('Reference image dimensions exceed the input size limit')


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


def normalize_reference(data, *, max_bytes, max_side, max_pixels):
    """Keep verified PNG bytes or convert one JPEG/WebP frame to PNG."""
    try:
        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            if len(data) > max_bytes:
                raise MediaLimitError('Normalized references exceed the PNG byte limits')
            _verify_png(data, max_side, max_pixels)
            return data
        with Image.open(BytesIO(data), formats=['JPEG', 'WEBP']) as image:
            _check_dimensions(image.size, max_side, max_pixels)
            if getattr(image, 'is_animated', False):
                raise ValueError('Animated WebP is unsupported')
            ImageOps.exif_transpose(image, in_place=True)
            with image.convert('RGBA' if 'A' in image.getbands() else 'RGB') as normalized, BytesIO() as output:
                normalized.save(output, format='PNG')
                if output.tell() > max_bytes:
                    raise MediaLimitError('Normalized references exceed the PNG byte limits')
                return output.getvalue()
    except MediaLimitError:
        raise
    except Image.DecompressionBombError as exc:
        raise MediaLimitError('Reference image dimensions exceed the input size limit') from exc
    except _INVALID_IMAGE as exc:
        raise ValueError('Each reference must be a valid single-frame PNG, JPEG or WebP') from exc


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
