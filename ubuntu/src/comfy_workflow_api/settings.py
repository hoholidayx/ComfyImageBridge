"""Checkout configuration shared by the SDK and lifecycle scripts."""
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path
import re
import shutil
import stat
import tomllib
from urllib.parse import urlsplit

from .workflows import h3_image
from .workflows.h3_omni import max_total_image_pixels


_PRIVATE_NETWORKS = tuple(map(IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))
_PCI_ADDRESS = re.compile(r'[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]')


def private_lan(address):
    return any(address in network for network in _PRIVATE_NETWORKS)


def mcp_listen(settings):
    config = settings.get('mcp', {})
    if not isinstance(config, dict):
        raise ValueError('mcp must be a configuration table')
    host, port = config.get('host', '127.0.0.1'), config.get('port', 8787)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('mcp.port must be an integer from 1 to 65535')
    if host == 'lan':
        return host, port
    try:
        address = IPv4Address(host) if isinstance(host, str) else None
    except ValueError:
        address = None
    if address is None or not (address.is_loopback or private_lan(address)):
        raise ValueError('mcp.host must be lan or an explicit loopback or private LAN IPv4 address')
    return str(address), port


def module_root(root=None):
    return Path(root or os.environ.get('COMFY_WORKFLOW_HOME') or
                Path(__file__).resolve().parents[2]).expanduser().resolve()


def resolve_path(value, base):
    path = Path(value).expanduser()
    return (path if path.is_absolute() else Path(base)/path).resolve()


def service_paths(root, settings):
    service = settings.get('service', {})
    comfy = resolve_path(service.get('comfy_dir', '~/workspace/ComfyUI'), root)
    run = resolve_path(service.get('run_script', 'run_comfyui.sh'), comfy)
    uv = service.get('uv_bin') or os.environ.get('COMFY_UV_BIN') or shutil.which('uv') or '~/.local/bin/uv'
    return comfy, run, resolve_path(uv, root)


def config_path(root):
    return Path(os.environ.get('COMFY_BRIDGE_CONFIG') or Path(root)/'config/settings.toml').resolve()


def bridge_base_url(settings):
    value = settings.get('base_url')
    target = urlsplit(value) if isinstance(value, str) else None
    if (target is None or target.scheme != 'http' or target.hostname not in ('127.0.0.1', 'localhost', '::1')
            or target.username is not None or target.query or target.fragment or target.port == 0):
        raise ValueError('The Bridge service requires a configured loopback ComfyUI HTTP URL')
    return value


def load_settings(root):
    settings = tomllib.loads(config_path(root).read_text(encoding="utf-8-sig"))
    h3_image.configure(settings)
    comfy, _, _ = service_paths(root, settings)
    settings['data_dir'] = str(resolve_path(settings.get('data_dir', 'data'), root))
    qwen = settings.setdefault('qwen_image', {})
    if not isinstance(qwen, dict) or type(qwen.setdefault('scoped_edit_miopen', False)) is not bool:
        raise ValueError('qwen_image.scoped_edit_miopen must be a boolean')
    image_jobs = settings.setdefault('image_jobs', {})
    if not isinstance(image_jobs, dict):
        raise ValueError('image_jobs must be a configuration table')
    mcp = settings.get('mcp')
    legacy_limit = mcp.get('max_pending_tasks', 8) if isinstance(mcp, dict) else 8
    max_pending = image_jobs.setdefault('max_pending_tasks', legacy_limit)
    if type(max_pending) is not int or max_pending < 1:
        raise ValueError('image_jobs.max_pending_tasks must be a positive integer')
    openai_images = settings.setdefault('openai_images', {})
    if not isinstance(openai_images, dict) or type(openai_images.setdefault('enabled', False)) is not bool:
        raise ValueError('openai_images.enabled must be a boolean')
    image_wait = openai_images.setdefault('wait_timeout_seconds', 120)
    if type(image_wait) is not int or not 1 <= image_wait <= 1200:
        raise ValueError('openai_images.wait_timeout_seconds must be an integer from 1 to 1200')
    omni = settings.setdefault('omni', {})
    if not isinstance(omni, dict) or type(omni.setdefault('enabled', False)) is not bool:
        raise ValueError('omni.enabled must be a boolean')
    for key in ('multiref_enabled', 'av_references_enabled'):
        if type(omni.setdefault(key, False)) is not bool:
            raise ValueError(f'omni.{key} must be a boolean')
    from .workflows.h3_omni.compiler import max_output_side, parse_resolution
    image_profiles = omni.get('image_profiles', [])
    if not isinstance(image_profiles, list):
        raise ValueError('omni.image_profiles must be a list of verified resolutions and image counts')
    seen_resolutions = set()
    for profile in image_profiles:
        if not isinstance(profile, dict) or profile.keys() != {'resolution', 'max_images'}:
            raise ValueError('Each Omni image profile requires resolution and max_images')
        width, height = parse_resolution(profile['resolution'])
        if (min(width, height) < 32 or max(width, height) > max_output_side or width % 16 or height % 16
                or type(profile['max_images']) is not int or not 1 <= profile['max_images'] <= 11
                or (width, height) in seen_resolutions):
            raise ValueError('Omni image profiles require unique 16-pixel dimensions up to 1280 and 1–11 image slots')
        seen_resolutions.add((width, height))
        profile['resolution'] = f'{width}x{height}'
    profiles = omni.get('retake_profiles', [])
    if not isinstance(profiles, list):
        raise ValueError('omni.retake_profiles must be a list of verified resolution and frame ranges')
    for profile in profiles:
        if not isinstance(profile, dict) or profile.keys() != {'resolution', 'min_frames', 'max_frames'}:
            raise ValueError('Each retake profile requires resolution, min_frames and max_frames')
        width, height = parse_resolution(profile['resolution'])
        if (min(width, height) < 32 or max(width, height) > 8192 or width % 32 or height % 32
                or type(profile['min_frames']) is not int or type(profile['max_frames']) is not int
                or not 96 <= profile['min_frames'] <= profile['max_frames'] <= 360):
            raise ValueError('Retake profiles require 32-pixel dimensions and a verified range within 96–360 frames')
        profile['resolution'] = f'{width}x{height}'
    image_budget = omni.setdefault('max_total_image_pixels', max_total_image_pixels)
    if type(image_budget) is not int or not 1 <= image_budget <= max_total_image_pixels:
        raise ValueError(f'omni.max_total_image_pixels must be an integer from 1 to {max_total_image_pixels}')
    if 'output_dimensions' in omni:
        from .workflows.h3_omni.compiler import default_dimensions, default_resolution, dimensions_allowed

        limits = omni['output_dimensions']
        keys = {'min_width', 'max_width', 'width_step', 'min_height', 'max_height', 'height_step'}
        if (not isinstance(limits, dict) or limits.keys() != keys
                or any(type(value) is not int or value < 1 for value in limits.values())):
            raise ValueError('omni.output_dimensions requires positive integer min, max and step for width and height')
        if not dimensions_allowed(default_dimensions, limits):
            raise ValueError(f'omni.output_dimensions must include the default {default_resolution} on its grid')
    if os.name != 'nt' and omni['enabled'] and not _PCI_ADDRESS.fullmatch(str(omni.get('gpu_pci', ''))):
        raise ValueError('omni.gpu_pci must be a PCI address such as 0000:03:00.0')
    environment = settings.setdefault('environment_monitor', {})
    if not isinstance(environment, dict) or type(environment.setdefault('auto_start', False)) is not bool:
        raise ValueError('environment_monitor.auto_start must be a boolean')
    pci = environment.get('gpu_pci')
    if pci is not None and (not isinstance(pci, str) or not _PCI_ADDRESS.fullmatch(pci)):
        raise ValueError('environment_monitor.gpu_pci must be a PCI address such as 0000:03:00.0')
    if pci is not None and omni['enabled'] and pci != omni['gpu_pci']:
        raise ValueError('environment_monitor.gpu_pci must match omni.gpu_pci when Omni is enabled')
    gateway = settings.setdefault('gateway', {})
    if not isinstance(gateway, dict) or type(gateway.setdefault('max_pending_tasks', 8)) is not int or gateway['max_pending_tasks'] < 1:
        raise ValueError('gateway.max_pending_tasks must be a positive integer')
    retention = settings.setdefault('retention', {})
    for key, default in (('max_tasks', 100), ('log_max_bytes', 8 * 1024**2), ('log_backups', 3)):
        value = retention.setdefault(key, default)
        if type(value) is not int or value < 1:
            raise ValueError(f'retention.{key} must be a positive integer')
    retention.setdefault('auto_cleanup', True)
    if type(retention['auto_cleanup']) is not bool:
        raise ValueError('retention.auto_cleanup must be a boolean')
    for kind in ('output', 'input'):
        key = f'comfy_{kind}_dir'
        path = Path(retention.get(key) or comfy/kind/'comfy-workflow-api').expanduser()
        # Preserve symlinks for retention._safe_root to reject before deleting.
        retention[key] = str((path if path.is_absolute() else Path(root)/path).absolute())
    return settings


def environment_gpu_pci(settings):
    configured = settings.get('environment_monitor', {}).get('gpu_pci')
    omni = settings.get('omni', {}).get('gpu_pci')
    return configured or (omni if _PCI_ADDRESS.fullmatch(str(omni)) else None)


def gateway_clients(root, settings):
    clients = settings['gateway'].get('client_tokens')
    if not isinstance(clients, dict) or not clients:
        raise ValueError('Enabled native workflows require gateway.client_tokens')
    secrets = {}
    for name, filename in clients.items():
        if not re.fullmatch(r'[a-zA-Z0-9._-]{1,64}', name) or not isinstance(filename, str) or not filename:
            raise ValueError('Invalid Bridge client name or token file')
        path = resolve_path(filename, root)
        with path.open('r', encoding='ascii') as stream:
            info = os.fstat(stream.fileno())
            if os.name == 'nt':
                from .platforms.windows import private_token
                private = stat.S_ISREG(info.st_mode) and private_token(stream)
            else:
                private = stat.S_ISREG(info.st_mode) and not (info.st_mode & 0o077) and info.st_uid == os.geteuid()
            if not private:
                raise ValueError('Bridge token files must be private to the service user')
            secret = stream.read(257).strip()
        if not re.fullmatch(r'[A-Za-z0-9._~-]{32,256}', secret) or secret in secrets.values():
            raise ValueError('Invalid or duplicate Bridge credential')
        secrets[name] = secret
    return secrets
