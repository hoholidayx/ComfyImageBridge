"""Inspect a verified video MP4 with ffprobe or the target host PyAV."""
import argparse
import json
from pathlib import Path
import subprocess
import sys


def inspect_with_pyav(path, width=768, height=448, *, require_audio=False, forbid_audio=False, frames=None):
    """Private subprocess entry point, using the existing ComfyUI Python environment."""
    expected = 124 if frames is None else frames
    try:
        import av
    except (ImportError, OSError):
        return 69  # EX_UNAVAILABLE
    try:
        with av.open(str(path), mode='r', format='mov', options={'protocol_whitelist': 'file,pipe'}) as video:
            stream = next(s for s in video.streams.video
                          if not (getattr(s.disposition, 'value', s.disposition) & 0x400))  # attached picture
            rate = stream.average_rate
            if (stream.width, stream.height) != (width, height) or not rate or rate.numerator != 24 * rate.denominator:
                return 65  # EX_DATAERR
            if forbid_audio and video.streams.audio:
                return 65
            streams = [stream]
            if require_audio:
                if not video.streams.audio:
                    return 65
                streams.append(video.streams.audio[0])
            count = 0
            samples = 0
            for frame in video.decode(*streams):
                if isinstance(frame, av.AudioFrame):
                    if frame.sample_rate != 32000 or len(frame.layout.channels) != 2:
                        return 65
                    if frames is not None and samples == 0 and (
                            frame.pts is None or frame.time_base is None or abs(frame.pts * frame.time_base) > 1024 / 32000):
                        return 65
                    samples += frame.samples
                    continue
                count += 1
                if count > expected or (frame.width, frame.height) != (width, height):
                    return 65
            if require_audio and (not samples or (frames is not None and abs(samples - frames * 32000 / 24) > 1024)):
                return 65
            return 0 if count == expected else 65
    except Exception:
        return 65


def verify_mp4(path, comfy_python, width=768, height=448, *, require_audio=False, forbid_audio=False, frames=None, ffprobe='ffprobe'):
    expected = 124 if frames is None else frames
    invalid = f'Video output must be a decodable {width}×{height}, {expected}-frame MP4 at 24 fps'
    if require_audio:
        invalid += ' with decodable 32 kHz stereo audio'
    if forbid_audio:
        invalid += ' without any audio stream'
    probe = [ffprobe, '-v', 'error', '-protocol_whitelist', 'file,pipe', '-count_frames']

    def stream(kind, entries):
        command = [*probe, '-select_streams', kind, '-show_entries', 'stream=' + entries, '-of', 'json', str(path)]
        return json.loads(subprocess.check_output(command, timeout=90, stderr=subprocess.DEVNULL))['streams']

    try:
        s = stream('V:0', 'width,height,avg_frame_rate,nb_read_frames')[0]
        if (s['width'], s['height'], s['avg_frame_rate'], s['nb_read_frames']) != (width, height, '24/1', str(expected)):
            raise ValueError(invalid)
        if forbid_audio and stream('a', 'index'):
            raise ValueError(invalid)
        if require_audio:
            audio = stream('a:0', 'sample_rate,channels,nb_read_frames,duration,start_time')[0]
            if frames is not None and not (abs(float(audio['duration']) - frames / 24) <= 1024 / 32000
                                           and abs(float(audio['start_time'])) <= 1024 / 32000):
                raise ValueError(invalid)
            if audio['sample_rate'] != '32000' or audio['channels'] != 2 or int(audio['nb_read_frames']) < 1:
                raise ValueError(invalid)
        return
    except (FileNotFoundError, PermissionError):
        pass
    except (subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError(invalid)
    if comfy_python is None:
        raise RuntimeError('Video on Windows requires ffprobe. Set video.ffprobe_path or omni.ffprobe_path or add it to PATH')
    command = [comfy_python, '-I', '-B', Path(__file__).resolve(), '--inspect-mp4', path, str(width), str(height)]
    if require_audio:
        command.append('--require-audio')
    if forbid_audio:
        command.append('--forbid-audio')
    if frames is not None:
        command.extend(['--frames', str(frames)])
    try:
        probe = subprocess.run(command, timeout=90, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    except (FileNotFoundError, PermissionError):
        raise RuntimeError('Video requires ffprobe or PyAV in the configured ComfyUI environment')
    except subprocess.TimeoutExpired:
        raise ValueError(invalid)
    if probe.returncode in (2, 65):
        raise ValueError(invalid)
    if probe.returncode != 0:
        raise RuntimeError('Video requires ffprobe or PyAV in the configured ComfyUI environment')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--inspect-mp4', type=Path, required=True)
    parser.add_argument('--require-audio', action='store_true')
    parser.add_argument('--forbid-audio', action='store_true')
    parser.add_argument('--frames', type=int)
    parser.add_argument('dimensions', type=int, nargs='*', metavar='PIXELS')
    args = parser.parse_args()
    if len(args.dimensions) not in (0, 2) or any(value < 1 for value in args.dimensions):
        parser.error('Provide both positive dimensions or omit them for the default dimensions')
    return inspect_with_pyav(args.inspect_mp4, *args.dimensions, require_audio=args.require_audio, forbid_audio=args.forbid_audio, frames=args.frames)


if __name__ == "__main__":
    sys.exit(main())
