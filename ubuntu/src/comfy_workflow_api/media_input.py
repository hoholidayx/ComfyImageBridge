"""Decode bounded PNG input for the HTTP and MCP adapters."""
import base64
from io import BytesIO
import struct
import zlib

from PIL import Image

from .client import png_size


def decode_pngs(images, *, max_image_bytes, max_total_bytes, max_side, max_pixels):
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
        try:
            width, height = png_size(data)
            if not (0 < width <= max_side and 0 < height <= max_side
                    and width * height <= max_pixels):
                raise ValueError('PNG dimensions exceed the input size limit')
            with Image.open(BytesIO(data), formats=['PNG']) as image:
                if image.is_animated:
                    raise ValueError('Animated PNG is unsupported')
                image.verify()
            with Image.open(BytesIO(data), formats=['PNG']) as image:
                image.load()
        except (OSError, ValueError, SyntaxError, EOFError, struct.error, zlib.error, Image.DecompressionBombError) as exc:
            raise ValueError('Reference image must be a valid, bounded PNG') from exc
        decoded.append(data)
        remaining -= len(data)
    return tuple(decoded)
