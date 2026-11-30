"""Inspect a verified H3 Omni MP4 with ffprobe or the target host PyAV."""
import argparse
import json
from pathlib import Path
import subprocess
import sys


def inspect_with_pyav(path, width=768, height=448):
    """Private subprocess entry point, using the existing ComfyUI Python environment."""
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
            count = 0
            for frame in video.decode(stream):
                count += 1
                if count > 124 or (frame.width, frame.height) != (width, height):
                    return 65
            return 0 if count == 124 else 65
    except Exception:
        return 65


def verify_mp4(path, comfy_python, width=768, height=448):
    invalid = f'H3 Omni output must be a decodable {width}×{height}, 124-frame MP4 at 24 fps'
    command = ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-select_streams', 'V:0',
               '-count_frames', '-show_entries', 'stream=width,height,avg_frame_rate,nb_read_frames',
               '-of', 'json', str(path)]
    try:
        s = json.loads(subprocess.check_output(command, timeout=90, stderr=subprocess.DEVNULL))['streams'][0]
        if (s['width'], s['height'], s['avg_frame_rate'], s['nb_read_frames']) != (width, height, '24/1', '124'):
            raise ValueError(invalid)
        return
    except (FileNotFoundError, PermissionError):
        pass
    except (subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError(invalid)
    try:
        probe = subprocess.run([comfy_python, '-I', '-B', Path(__file__).resolve(), '--inspect-mp4', path, str(width), str(height)],
                               timeout=90, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (FileNotFoundError, PermissionError):
        raise RuntimeError('H3 Omni requires ffprobe or PyAV in the configured ComfyUI environment')
    except subprocess.TimeoutExpired:
        raise ValueError(invalid)
    if probe.returncode in (2, 65):
        raise ValueError(invalid)
    if probe.returncode != 0:
        raise RuntimeError('H3 Omni requires ffprobe or PyAV in the configured ComfyUI environment')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--inspect-mp4', type=Path, required=True)
    parser.add_argument('dimensions', type=int, nargs='*', metavar='PIXELS')
    args = parser.parse_args()
    if len(args.dimensions) not in (0, 2) or any(value < 1 for value in args.dimensions):
        parser.error('Provide both positive dimensions or omit them for the legacy defaults')
    return inspect_with_pyav(args.inspect_mp4, *args.dimensions)


if __name__ == "__main__":
    sys.exit(main())
