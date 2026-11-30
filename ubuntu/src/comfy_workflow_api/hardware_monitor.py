"""Compatibility entry point for the monitor and its SMTP child."""
from .operations.hardware.config import smtp_configuration
from .operations.hardware.events import EventStore, QueueFull, queue_event
from .operations.hardware.monitor import check, main, run
from .operations.hardware.status import status

__all__ = ['EventStore', 'QueueFull', 'check', 'main', 'queue_event', 'run', 'smtp_configuration', 'status']


if __name__ == '__main__':
    raise SystemExit(main())
