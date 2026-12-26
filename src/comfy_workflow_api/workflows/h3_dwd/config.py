"""Validate deployment-specific DWD calibration without imaging dependencies."""
from ..video.timing import default_frames, valid_calibration_frames
from ..video.graph import measured_size_allowed, parse_resolution


def configure(settings, *, supported):
    config = settings.setdefault('h3_dwd', {})
    if (not isinstance(config, dict) or config.keys() - {'enabled', 'resource_limits'}
            or type(config.setdefault('enabled', False)) is not bool):
        raise ValueError('h3_dwd requires a boolean enabled and optional resource_limits table array')
    limits = config.get('resource_limits', [])
    if not isinstance(limits, list) or (config['enabled'] and not limits):
        raise ValueError('h3_dwd.resource_limits must list measured resolutions and seconds when enabled')
    if config['enabled'] and not supported:
        raise ValueError('H3 DWD has measured resource profiles on Windows only')
    seen = set()
    for item in limits:
        if not isinstance(item, dict) or item.keys() - {'frames'} != {'resolution', 'seconds'}:
            raise ValueError('Each H3 DWD resource profile requires resolution and seconds, with optional frames')
        width, height = parse_resolution(item['resolution'])
        resolution = f'{width}x{height}'
        count = item.get('frames', default_frames)
        if not valid_calibration_frames(count):
            raise ValueError('H3 DWD profiles require an aligned H3 frame count')
        if ((resolution, count) in seen or not measured_size_allowed((width, height)) or type(item['seconds']) is not int
                or item['seconds'] < 1):
            raise ValueError('H3 DWD profiles require unique frames and even dimensions of at least 32 and positive seconds')
        seen.add((resolution, count))
        item['resolution'] = resolution
