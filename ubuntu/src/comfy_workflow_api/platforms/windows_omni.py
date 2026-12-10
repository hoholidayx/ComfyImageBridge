"""Windows lifecycle adapter for Omni on an already-running ComfyUI."""
from contextlib import contextmanager
from threading import Event, Thread


class NoTaskResources:
    """Leave Linux-only resource telemetry unavailable."""

    def sample(self, *, before_submit=False):
        pass

    def save(self, scope):
        pass


def start_guarded_worker(worker, task_id, owner, progress_client_id):
    """Transfer the receipt lock to a thread without inheriting Windows file handles.

    The caller still holds the dispatcher's shared GPU lock. Do not return until
    the worker has exited its submission section, after the request receipt is
    recorded. The receipt lock stays held for subsequent queue/history polling.
    """
    submitted = Event()

    @contextmanager
    def handoff():
        try:
            yield
        finally:
            submitted.set()

    def run():
        try:
            with owner:
                worker(task_id, handoff(), progress_client_id=progress_client_id)
        finally:
            # Also release the dispatcher if startup failed before submission.
            submitted.set()

    Thread(target=run, name=f'omni-{task_id}', daemon=True).start()
    submitted.wait()
