"""Compatible Bridge entry point. Never import Linux-only management on Windows."""
from .gateway.app import SERVICE, create_app
from .platforms import host

create_managed_app, main = host.gateway()


__all__ = ['SERVICE', 'create_app', 'create_managed_app', 'main']


if __name__ == '__main__':
    main()
