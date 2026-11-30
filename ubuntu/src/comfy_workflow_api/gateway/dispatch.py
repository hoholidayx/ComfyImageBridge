"""Schedule one pending task across both queues after observing active jobs."""
from contextlib import contextmanager
import fcntl


@contextmanager
def gpu_slot(path, *, shared=False):
    # Closing just this descriptor leaves the lock with an inherited guarded worker.
    with path.open('ab') as lock:
        try:
            fcntl.flock(lock, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield lock


def dispatch_tick(images, native):
    images.observe_next()
    native.observe_next()
    waiting_native = native.pending()
    waiting_image = images.pending_created()
    if waiting_native is not None and (waiting_image is None or waiting_native[1] <= waiting_image):
        with gpu_slot(native.slot) as slot:
            if slot is not None:
                native.dispatch(waiting_native[0], slot)
    elif waiting_image is not None:
        with gpu_slot(native.slot, shared=True) as slot:
            if slot is not None:
                images.dispatch_next()
