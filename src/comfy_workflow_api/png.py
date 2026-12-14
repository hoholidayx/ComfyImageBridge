"""Validate ComfyUI PNG output using bounded buffers and the Python standard library."""
from binascii import crc32
import struct
import zlib


_SIGNATURE = b'\x89PNG\r\n\x1a\n'
_BUFFER_SIZE = 64 * 1024
_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
          (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def png_size(data):
    if len(data) < 24 or data[:8] != _SIGNATURE or data[12:16] != b'IHDR':
        raise ValueError('Only PNG images are supported')
    return struct.unpack_from('>II', data, 16)


def _chunks(data):
    view = memoryview(data)
    offset = 8
    while offset + 12 <= len(view):
        length, kind = struct.unpack_from('>I4s', view, offset)
        end = offset + 8 + length
        if length >= 2**31 or end + 4 > len(view):
            break
        if crc32(view[offset + 4:end]) != struct.unpack_from('>I', view, end)[0]:
            raise ValueError('Corrupt PNG chunk')
        if kind == b'IEND' and (length or end + 4 != len(view)):
            raise ValueError('Invalid PNG end')
        yield kind, view[offset + 8:end]
        if kind == b'IEND':
            return
        offset = end + 4
    raise ValueError('Incomplete PNG output')


def _compressed_pixels(chunks, color, depth):
    palette = started = ended = False
    for kind, payload in chunks:
        if kind == b'IDAT':
            if ended or (color == 3 and not palette):
                raise ValueError('Invalid PNG image data order')
            started = True
            for offset in range(0, len(payload), _BUFFER_SIZE):
                yield payload[offset:offset + _BUFFER_SIZE]
        elif kind == b'IEND':
            if not started:
                raise ValueError('Missing PNG image data')
            return
        elif kind == b'PLTE':
            maximum = 3 * (2**depth if color == 3 else 256)
            if palette or started or color in (0, 4) or not 0 < len(payload) <= maximum or len(payload) % 3:
                raise ValueError('Invalid PNG palette')
            palette = True
        elif not kind.isalpha() or not kind[:1].islower():
            raise ValueError('Unexpected critical PNG chunk')
        elif started:
            ended = True


def _scanlines(width, height, bits, interlace):
    for x, y, dx, dy in _ADAM7 if interlace else ((0, 0, 1, 1),):
        if width <= x or height <= y:
            continue
        columns = (width - x + dx - 1) // dx
        row_bytes = 1 + (columns * bits + 7) // 8
        for _ in range(y, height, dy):
            yield row_bytes


def png_file_size(data, *, expected_size=None):
    width, height = png_size(data)
    if expected_size is not None and (width, height) != expected_size:
        raise ValueError('PNG dimensions differ from the expected canvas')
    chunks = _chunks(data)
    kind, header = next(chunks)
    if kind != b'IHDR' or len(header) != 13 or not (0 < width < 2**31 and 0 < height < 2**31):
        raise ValueError('Invalid PNG header')
    depth, color, compression, filtering, interlace = header[8:]
    if depth not in _DEPTHS.get(color, ()) or compression or filtering or interlace not in (0, 1):
        raise ValueError('Unsupported PNG header')
    rows = _scanlines(width, height, depth * _CHANNELS[color], interlace)
    remaining = 0
    decoder = zlib.decompressobj()
    for compressed in _compressed_pixels(chunks, color, depth):
        while compressed:
            try:
                pixels = decoder.decompress(compressed, _BUFFER_SIZE)
            except zlib.error as exc:
                raise ValueError('Invalid PNG compressed pixels') from exc
            if decoder.unused_data:
                raise ValueError('Extra data after the PNG compressed stream')
            compressed = decoder.unconsumed_tail
            offset = 0
            while offset < len(pixels):
                if not remaining:
                    remaining = next(rows, 0)
                    if not remaining or pixels[offset] > 4:
                        raise ValueError('Invalid PNG scanline')
                used = min(remaining, len(pixels) - offset)
                offset += used
                remaining -= used
    if not decoder.eof or remaining or next(rows, 0):
        raise ValueError('Incomplete PNG pixels')
    return width, height
