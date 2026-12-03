"""Validate the actual RIFF frames, not just the WAV header or filename."""
import hashlib
import math
import struct


MAX_WAV_BYTES = 16 * 1024**2
MAX_WAV_SECONDS = 180
_PCM_GUID = bytes.fromhex('0100000000001000800000aa00389b71')


def audio_metadata(wav: bytes, *, max_seconds: float = MAX_WAV_SECONDS) -> dict:
    """Read a bounded, complete 24 kHz mono PCM16 WAVE. Durations are in seconds."""
    if not isinstance(wav, bytes) or not 44 <= len(wav) <= MAX_WAV_BYTES:
        raise ValueError('Invalid WAV size')
    if not (math.isfinite(max_seconds) and 0 < max_seconds <= MAX_WAV_SECONDS):
        raise ValueError('Invalid WAV duration limit')
    if wav[:4] != b'RIFF' or wav[8:12] != b'WAVE' or struct.unpack_from('<I', wav, 4)[0] != len(wav) - 8:
        raise ValueError('Invalid or incomplete RIFF/WAVE')
    offset, chunks, fmt, frames = 12, 0, False, None
    while offset < len(wav):
        chunks += 1
        if chunks > 256 or offset + 8 > len(wav):
            raise ValueError('Invalid WAV chunk header')
        chunk, size = struct.unpack_from('<4sI', wav, offset)
        start = offset + 8
        end = start + size
        offset = end + (size & 1)  # RIFF chunks are padded to an even byte boundary.
        if offset > len(wav):
            raise ValueError('Truncated WAV chunk')
        if chunk == b'fmt ':
            if fmt or size < 16:
                raise ValueError('Invalid WAV format chunk')
            tag, channels, rate, byte_rate, align, bits = struct.unpack_from('<HHIIHH', wav, start)
            if (channels, rate, byte_rate, align, bits) != (1, 24000, 48000, 2, 16):
                raise ValueError('Expected 24 kHz mono PCM16')
            if tag == 1:
                if not (size == 16 or (size == 18 and wav[start + 16:end] == b'\0\0')):
                    raise ValueError('Invalid PCM format size')
            elif tag == 0xfffe and size == 40:
                extension, valid_bits, channel_mask = struct.unpack_from('<HHI', wav, start + 16)
                if (extension != 22 or valid_bits != 16 or channel_mask.bit_count() > 1
                        or wav[start + 24:end] != _PCM_GUID):
                    raise ValueError('Unsupported extensible WAV format')
            else:
                raise ValueError('WAV audio is not linear PCM')
            fmt = True
        elif chunk == b'data':
            if not fmt or frames is not None or not size or size % 2:
                raise ValueError('Invalid WAV frame data')
            frames = size // 2
    if not frames or frames > 24000 * max_seconds:
        raise ValueError('Invalid WAV duration')
    return {'sha256': hashlib.sha256(wav).hexdigest(), 'bytes': len(wav), 'frames': frames,
            'sample_rate': 24000, 'channels': 1, 'sample_width': 2, 'duration_seconds': frames / 24000}
