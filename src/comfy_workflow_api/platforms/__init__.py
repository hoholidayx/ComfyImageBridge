"""Select the host adapter once without loading its service manager."""
import os

if os.name == 'nt':
    from . import windows_host as host
else:
    from . import posix as host
