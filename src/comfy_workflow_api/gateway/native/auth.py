"""Native API client identity shared by HTTP and MCP video calls."""
from hmac import compare_digest
import re

from .jobs import JobError


request_key_pattern = re.compile(r'[a-zA-Z0-9._-]{1,128}', re.ASCII)


def authorize(header, clients):
    scheme, _, credential = header.partition(' ')
    if scheme.lower() == 'bearer' and credential and credential.isascii():
        for name, secret in clients.items():
            if compare_digest(credential, secret):
                return name
    raise JobError(401, 'unauthorized', 'A Bridge service credential is required')
