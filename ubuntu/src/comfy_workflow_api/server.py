"""Compatible Bridge entry point. Never import Linux-only management on Windows."""
import os
from .gateway.app import SERVICE, create_app
if os.name == 'nt':
    from .platforms.windows_gateway import create_managed_app, main
else:
    from .gateway.bootstrap import create_managed_app, main

__all__ = ['SERVICE', 'create_app', 'create_managed_app', 'main']


if __name__ == '__main__':
    main()
