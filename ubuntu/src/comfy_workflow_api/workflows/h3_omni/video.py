"""Inspect a verified H3 Omni MP4 with ffprobe or the target host PyAV."""
import json
from pathlib import Path
import subprocess
import sys


def inspect_with_pyav(path):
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
            if (stream.width, stream.height) != (768, 448) or not rate or rate.numerator != 24 * rate.denominator:
                return 65  # EX_DATAERR
            count = 0
            for frame in video.decode(stream):
                count += 1
                if count > 124 or (frame.width, frame.height) != (768, 448):
                    return 65
            return 0 if count == 124 else 65
    except Exception:
        return 65


def verify_mp4(path, comfy_python):
    command = ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-select_streams', 'V:0',
               '-count_frames', '-show_entries', 'stream=width,height,avg_frame_rate,nb_read_frames',
               '-of', 'json', str(path)]
    try:
        s = json.loads(subprocess.check_output(command, timeout=90, stderr=subprocess.DEVNULL))['streams'][0]
        if (s['width'], s['height'], s['avg_frame_rate'], s['nb_read_frames']) != (768, 448, '24/1', '124'):
            raise ValueError('H3 Omni output must be a decodable 768×448, 124-frame MP4 at 24 fps')
        return
    except (FileNotFoundError, PermissionError):
        pass
    except (subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError('H3 Omni output must be a decodable 768×448, 124-frame MP4 at 24 fps')
    try:
        probe = subprocess.run([comfy_python, '-I', '-B', Path(__file__).resolve(), '--inspect-mp4', path],
                               timeout=90, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (FileNotFoundError, PermissionError):
        raise RuntimeError('H3 Omni requires ffprobe or PyAV in the configured ComfyUI environment')
    except subprocess.TimeoutExpired:
        raise ValueError('H3 Omni output must be a decodable 768×448, 124-frame MP4 at 24 fps')
    if probe.returncode == 65:
        raise ValueError('H3 Omni output must be a decodable 768×448, 124-frame MP4 at 24 fps')
    if probe.returncode != 0:
        raise RuntimeError('H3 Omni requires ffprobe or PyAV in the configured ComfyUI environment')


if __name__ == "__main__":
    sys.exit(inspect_with_pyav(Path(sys.argv[-1])))
