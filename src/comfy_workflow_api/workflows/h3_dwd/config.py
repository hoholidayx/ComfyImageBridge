"""Validate deployment-specific DWD calibration without imaging dependencies."""
from ..video import maximum_seconds
from ..video.graph import parse_resolution
from .compiler import dimensions_allowed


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
        if not isinstance(item, dict) or item.keys() != {'resolution', 'seconds'}:
            raise ValueError('Each H3 DWD resource profile requires resolution and seconds')
        width, height = parse_resolution(item['resolution'])
        resolution = f'{width}x{height}'
        if (resolution in seen or not dimensions_allowed(width, height) or type(item['seconds']) is not int
                or not 1 <= item['seconds'] <= maximum_seconds):
            raise ValueError('H3 DWD profiles require unique even dimensions up to 1280 and 1–600 seconds')
        seen.add(resolution)
        item['resolution'] = resolution
