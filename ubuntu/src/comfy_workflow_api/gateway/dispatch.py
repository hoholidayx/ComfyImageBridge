"""Schedule one pending task across both queues after observing active jobs."""
from ..storage import try_file_lock as gpu_slot


def dispatch_tick(images, native):
    images.observe_next()
    if native is None:
        images.dispatch_next()
        return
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
