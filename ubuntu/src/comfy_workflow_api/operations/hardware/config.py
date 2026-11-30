"""Hardware monitor settings and private SMTP configuration."""
from email.errors import HeaderParseError
from email.headerregistry import Address
import math
import os
from pathlib import Path
import re
import stat
import tomllib

from ...settings import load_settings


DEFAULTS = {
    'sample_seconds': 15, 'probe_timeout_seconds': 5, 'failure_samples': 3,
    'recovery_samples': 3, 'reminder_seconds': 1800,
    'temp_warning_margin': 10, 'temp_critical_margin': 5,
    'outbox_limit': 1000,
}


def configuration(root):
    settings = load_settings(root)
    config = {**DEFAULTS, **settings.get('monitor', {})}
    for key in DEFAULTS:
        value = config[key]
        if (isinstance(value, bool) or not isinstance(value, (float, int))
                or not math.isfinite(value) or value <= 0):
            raise ValueError(f'monitor.{key} must be positive')
    for key in ('failure_samples', 'recovery_samples', 'outbox_limit'):
        if int(config[key]) != config[key]:
            raise ValueError(f'monitor.{key} must be an integer')
        config[key] = int(config[key])
    if config['temp_warning_margin'] < config['temp_critical_margin']:
        raise ValueError('monitor temperature warning margin must cover critical margin')
    return config, Path(settings['data_dir'])/'hardware-monitor'


def _valid_cc_address(value):
    """Accept one bare mailbox, never a display name or an address-list header."""
    if (not isinstance(value, str) or not value or len(value) > 254
            or not value.isascii() or any(character.isspace() or ord(character) < 32
                                           or ord(character) == 127 for character in value)):
        return False
    try:
        address = Address(addr_spec=value)
    except (ValueError, TypeError, HeaderParseError, IndexError):
        # Python 3.12.3 can raise IndexError for a missing domain after @.
        return False
    if (not address.username or len(address.username) > 64 or not address.domain
            or len(address.domain) > 253 or address.addr_spec != value):
        return False
    return all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
               for label in address.domain.split('.'))


def smtp_configuration(root, config=None):
    """Return private settings to the sender only; errors never contain values."""
    config = config or configuration(root)[0]
    reference = config.get('smtp', {})
    filename = reference.get('secret_file') if isinstance(reference, dict) else None
    if not filename:
        return None, 'SMTP secret_file is not configured'
    path = Path(filename).expanduser()
    if not path.is_absolute():
        path = Path(root)/path
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 65536:
            return None, 'SMTP secret file must be a regular private file (0600)'
        if info.st_uid not in (os.getuid(), 0):
            return None, 'SMTP secret file has a different owner'
        content = tomllib.loads(path.read_text())
        value = content.get('smtp', content)
        if not isinstance(value, dict):
            raise ValueError()
        result = {
            'host': value.get('host'), 'port': value.get('port', 587),
            'security': value.get('security', 'starttls'),
            'username': value.get('username', ''), 'password': value.get('password', ''),
            'from_address': value.get('from_address'), 'to_addresses': value.get('to_addresses'),
            'cc_addresses': value.get('cc_addresses', []),
        }
        if result['security'] not in ('starttls', 'ssl'):
            return None, 'SMTP security must be starttls or ssl'
        if type(result['port']) is not int or not 1 <= result['port'] <= 65535:
            raise ValueError()
        for key in ('host', 'from_address'):
            if not isinstance(result[key], str) or not result[key] or any(c in result[key] for c in '\r\n'):
                raise ValueError()
        if not isinstance(result['to_addresses'], list) or not result['to_addresses']:
            raise ValueError()
        if any(not isinstance(item, str) or not item or any(c in item for c in '\r\n')
               for item in result['to_addresses']):
            raise ValueError()
        if not isinstance(result['cc_addresses'], list) or any(
                not _valid_cc_address(item) for item in result['cc_addresses']):
            raise ValueError()
        if not all(isinstance(result[key], str) for key in ('username', 'password')):
            raise ValueError()
        return result, None
    except (OSError, ValueError, TypeError):
        return None, 'SMTP secret file is missing, unreadable or invalid'
