"""Compatible Bridge entry point used by the console script and process manager."""
from .gateway.app import SERVICE, create_app
from .gateway.bootstrap import create_managed_app, main

__all__ = ['SERVICE', 'create_app', 'create_managed_app', 'main']


if __name__ == '__main__':
    main()
