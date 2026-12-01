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
max_video_width, max_video_height = 384, 224
min_video_frames, max_video_frames = 48, 90
reference_fps = 24
audio_rate = 32000
min_audio_samples, max_audio_samples = 64000, 134400

invalid_video = 'Reference video must be a silent H.264 yuv420p MP4, up to 384×224, with 48–90 frames at 24 fps'
invalid_audio = 'Reference audio must be a 32 kHz, 16-bit PCM WAV, mono or stereo, 2–4.2 seconds long'


class ReferenceInspectorUnavailable(RuntimeError):
    """The deployment cannot inspect a submitted reference video."""


def verify_reference_wav(data):
    try:
        with wave.open(BytesIO(data), 'rb') as audio:
            channels = audio.getnchannels()
            count = audio.getnframes()
            if (audio.getframerate() != audio_rate or audio.getsampwidth() != 2 or channels not in (1, 2)
                    or not min_audio_samples <= count <= max_audio_samples
                    or len(audio.readframes(count + 1)) != count * channels * 2):
                raise ValueError(invalid_audio)
    except (EOFError, wave.Error) as exc:
        raise ValueError(invalid_audio) from exc


def verify_reference_mp4(data, comfy_python):
    if len(data) > max_video_bytes or data[4:8] != b'ftyp':
        raise ValueError(invalid_video)
    command = [comfy_python, '-I', '-B', Path(__file__).resolve(), '--inspect-reference-mp4']
    try:
        result = subprocess.run(command, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=8)
    except OSError as exc:
        raise ReferenceInspectorUnavailable('Reference video inspection needs PyAV in the configured ComfyUI environment') from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Reference video exceeded the inspection deadline') from exc
    if result.returncode == 69:
        raise ReferenceInspectorUnavailable('Reference video inspection needs a working ComfyUI PyAV environment')
    if result.returncode != 0:
        raise ValueError(invalid_video)


def _inspect_frames(source, av):
    pixels = str(max_video_width * max_video_height)
    options = {'enable_drefs': '0', 'max_streams': '1', 'max_pixels': pixels, 'protocol_whitelist': 'file,pipe'}
    with av.open(BytesIO(source), mode='r', format='mov', options=options) as container:
        if len(container.streams) != 1 or not container.streams.video:
            return False
        stream = container.streams.video[0]
        codec = stream.codec_context
        width, height = codec.width, codec.height
        frame_period = Fraction(1, reference_fps)
        if (codec.name != 'h264' or not 0 < width <= max_video_width or not 0 < height <= max_video_height
                or stream.average_rate != reference_fps or not stream.time_base
                or not 0 < stream.time_base <= frame_period):
            return False
        if stream.frames and not min_video_frames <= stream.frames <= max_video_frames:
            return False
        codec.thread_count = 1
        codec.options = {'max_pixels': pixels, 'err_detect': 'explode'}
        start = previous = None
        count = 0
        for count, frame in enumerate(container.decode(stream), 1):
            if (count > max_video_frames or (frame.width, frame.height) != (width, height)
                    or frame.format.name != 'yuv420p' or frame.pts is None or frame.time_base != stream.time_base
                    or frame.is_corrupt):
                return False
            stamp = frame.pts * stream.time_base
            if start is None:
                start = stamp
            elif stamp <= previous or abs(stamp - start - (count - 1) * frame_period) > stream.time_base:
                return False
            previous = stamp
        return min_video_frames <= count <= max_video_frames and stream.frames in (0, count)


def _inspect_reference_mp4(source):
    if len(source) > max_video_bytes or source[4:8] != b'ftyp':
        return 65
    try:
        import av
    except (ImportError, OSError):
        return 69
    try:
        return 0 if _inspect_frames(source, av) else 65
    except (av.error.FFmpegError, ValueError, OSError, EOFError, OverflowError):
        return 65


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inspect-reference-mp4', action='store_true', required=True)
    parser.parse_args()
    if sys.platform == 'linux':
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        budget = 1024**3
        resource.setrlimit(resource.RLIMIT_AS, (budget if soft == resource.RLIM_INFINITY else min(soft, budget), hard))
    return _inspect_reference_mp4(sys.stdin.buffer.read(max_video_bytes + 1))


if __name__ == '__main__':
    sys.exit(main())
