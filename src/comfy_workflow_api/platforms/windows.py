"""Windows generation admission and ComfyUI readiness."""
from contextlib import contextmanager

from ..backend import BackendUnavailable
from .windows_comfyui import WindowsComfyUI
from .windows_idle import WindowsIdle
from .windows_process import listener_identity


class WindowsGenerationRuntime:
    def __init__(self, backend):
        self.comfy = WindowsComfyUI(backend)
        self.idle = WindowsIdle(self.comfy, backend.data)

    def instance(self):
        return listener_identity(self.comfy.port)

    def require_ready(self, check):
        with self.idle.activity():
            self.comfy.ensure()
            if check is not None:
                try:
                    ready = check()
                except (OSError, RuntimeError, ValueError) as exc:
                    raise BackendUnavailable('ComfyUI readiness check failed') from exc
                if not ready:
                    raise BackendUnavailable('ComfyUI failed the requested readiness check')

    def admission_ready(self, instance, check):
        return bool(instance and instance == self.instance() and (check is None or check()))

    @contextmanager
    def submitting(self, task_id, readiness):
        with self.idle.activity():
            instance = self.comfy.ensure()
            if readiness is not None and not readiness(instance):
                raise BackendUnavailable('ComfyUI listener changed before submission')
            yield instance

    def accepting(self, task_id):
        return self.idle.activity()

    fetching = accepting

    def protect_prompt(self, kind, task_id, prompt_id, instance):
        if not instance or self.instance() != instance:
            raise BackendUnavailable('ComfyUI listener changed before prompt submission')

    def ticket(self, task_id, *, remove=False):
        pass  # Windows sleep policy belongs to the host.

    def retired(self, instance):
        current = self.instance() if instance else None
        return {'service_instance_id': instance} if current is not None and current != instance else None

    def invalidate(self, state, reason):
        return None
