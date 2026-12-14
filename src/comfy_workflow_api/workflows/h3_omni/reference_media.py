"""Validate the bounded video and audio references used by the hybrid graph."""
import argparse
from fractions import Fraction
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import wave


max_video_bytes = 4 * 1024**2
max_audio_bytes = 1024**2
retake_video_bytes = 12 * 1024**2
retake_audio_bytes = 2 * 1024**2
max_video_width, max_video_height = 384, 224
min_video_frames, max_video_frames = 48, 90
reference_fps = 24
audio_rate = 32000
min_audio_samples, max_audio_samples = 64000, 134400

invalid_video = 'Reference video must be a silent H.264 yuv420p MP4, up to 384×224, with 48–90 frames at 24 fps'
invalid_audio = 'Reference audio must be a 32 kHz, 16-bit PCM WAV, mono or stereo, 2–4.2 seconds long'


class ReferenceInspectorUnavailable(RuntimeError):
    """The deployment cannot inspect a submitted reference video."""


def verify_reference_wav(data, *, samples=None):
    minimum, maximum = (min_audio_samples, max_audio_samples) if samples is None else (samples - 1, samples + 1)
    message = invalid_audio if samples is None else (
        f'Retake WAV must be 32 kHz PCM16 mono/stereo with {samples} samples per channel')
    try:
        with wave.open(BytesIO(data), 'rb') as audio:
            channels = audio.getnchannels()
            count = audio.getnframes()
            if (audio.getframerate() != audio_rate or audio.getsampwidth() != 2 or channels not in (1, 2)
                    or not minimum <= count <= maximum
                    or len(audio.readframes(count + 1)) != count * channels * 2):
                raise ValueError(message)
    except (EOFError, wave.Error) as exc:
        raise ValueError(message) from exc


def verify_reference_mp4(data, comfy_python, *, frames=None):
    byte_limit = max_video_bytes if frames is None else retake_video_bytes
    message = invalid_video if frames is None else (
        f'Retake reference must be a silent H.264 yuv420p MP4 at 24 fps with exactly {frames} frames, '
        'long edge up to 384 and short edge up to 224 pixels')
    if len(data) > byte_limit or data[4:8] != b'ftyp':
        raise ValueError(message)
    command = [comfy_python, '-I', '-B', Path(__file__).resolve(), '--inspect-reference-mp4']
    if frames is not None:
        command.extend(['--retake-frames', str(frames)])
    try:
        result = subprocess.run(command, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=8 if frames is None else 20)
    except OSError as exc:
        raise ReferenceInspectorUnavailable('Reference video inspection needs PyAV in the configured ComfyUI environment') from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Reference video exceeded the inspection deadline') from exc
    if result.returncode == 69:
        raise ReferenceInspectorUnavailable('Reference video inspection needs a working ComfyUI PyAV environment')
    if result.returncode != 0:
        raise ValueError(message)


def _inspect_frames(source, av, frames=None):
    minimum, maximum = (min_video_frames, max_video_frames) if frames is None else (frames, frames)
    pixels = str(max_video_width * max_video_height)
    options = {'enable_drefs': '0', 'max_streams': '1', 'max_pixels': pixels, 'protocol_whitelist': 'file,pipe'}
    with av.open(BytesIO(source), mode='r', format='mov', options=options) as container:
        if len(container.streams) != 1 or not container.streams.video:
            return False
        stream = container.streams.video[0]
        codec = stream.codec_context
        width, height = codec.width, codec.height
        frame_period = Fraction(1, reference_fps)
        long_side, short_side = (width, height) if frames is None else (max(width, height), min(width, height))
        if (codec.name != 'h264' or not 0 < long_side <= max_video_width or not 0 < short_side <= max_video_height
                or stream.average_rate != reference_fps or not stream.time_base
                or not 0 < stream.time_base <= frame_period):
            return False
        if stream.frames and not minimum <= stream.frames <= maximum:
            return False
        codec.thread_count = 1
        codec.options = {'max_pixels': pixels, 'err_detect': 'explode'}
        start = previous = None
        count = 0
        for count, frame in enumerate(container.decode(stream), 1):
            if (count > maximum or (frame.width, frame.height) != (width, height)
                    or frame.format.name != 'yuv420p' or frame.pts is None or frame.time_base != stream.time_base
                    or frame.is_corrupt):
                return False
            stamp = frame.pts * stream.time_base
            if start is None:
                start = stamp
            elif stamp <= previous or abs(stamp - start - (count - 1) * frame_period) > stream.time_base:
                return False
            previous = stamp
        return minimum <= count <= maximum and stream.frames in (0, count)


def _inspect_reference_mp4(source, frames=None):
    if len(source) > (max_video_bytes if frames is None else retake_video_bytes) or source[4:8] != b'ftyp':
        return 65
    try:
        import av
    except (ImportError, OSError):
        return 69
    try:
        return 0 if _inspect_frames(source, av, frames) else 65
    except (av.error.FFmpegError, ValueError, OSError, EOFError, OverflowError):
        return 65


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inspect-reference-mp4', action='store_true', required=True)
    parser.add_argument('--retake-frames', type=int)
    args = parser.parse_args()
    if args.retake_frames is not None and not 96 <= args.retake_frames <= 360:
        parser.error('Retake requires 96–360 frames')
    if sys.platform == 'linux':
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        budget = 1024**3
        resource.setrlimit(resource.RLIMIT_AS, (budget if soft == resource.RLIM_INFINITY else min(soft, budget), hard))
    limit = max_video_bytes if args.retake_frames is None else retake_video_bytes
    return _inspect_reference_mp4(sys.stdin.buffer.read(limit + 1), args.retake_frames)


if __name__ == '__main__':
    sys.exit(main())
