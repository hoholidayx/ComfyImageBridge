"""Two concurrent operations per MCP pool across processes using one data directory."""
from contextlib import contextmanager
import threading

from ...storage import try_file_lock


class CallSlots:
    def __init__(self, home, operation):
        self.paths = [home / f'mcp-{operation}-{i}.lock' for i in range(2)] if home is not None else []
        self.local = threading.BoundedSemaphore(2)

    @contextmanager
    def claim(self):
        # Embedded callers may supply an in-memory job implementation.
        if not self.paths:
            acquired = self.local.acquire(blocking=False)
            try:
                yield acquired
            finally:
                if acquired:
                    self.local.release()
            return
        for path in self.paths:
            with try_file_lock(path) as handle:
                if handle is not None:
                    yield True
                    return
        yield False
