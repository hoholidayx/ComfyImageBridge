"""Bind generation to the Ubuntu admission gate, render evidence and inhibitor."""
from contextlib import contextmanager
import uuid

from ..backend import BackendUnavailable
from .comfyui import admission, readiness, thermal_monitor
from .comfyui.readiness import managed_url
from .power import gate, guard


class UbuntuGenerationRuntime:
    def __init__(self, backend):
        self.backend = backend

    def require_ready(self, check):
        gate.assert_allowed(self.backend)
        if not (check() if check is not None else readiness.ready_instance(self.backend)):
            raise BackendUnavailable('ComfyUI is unavailable for generation')

    def admission_ready(self, instance, check):
        if check is not None:
            return bool(check())
        return instance is not None and readiness.ready_instance(self.backend) == instance

    @contextmanager
    def accepting(self, task_id):
        operation = str(uuid.uuid4())
        with admission.enqueue(self.backend, task_id, operation), guard.hold(
                self.backend, operation_id=operation, task_id=task_id, purpose='enqueue'):
            yield

    @contextmanager
    def submitting(self, task_id, readiness):
        operation = str(uuid.uuid4())

        def ready_for_dispatch(instance):
            if instance and managed_url(self.backend):
                thermal_monitor.require_dispatch(self.backend.data)
            return readiness(instance) if readiness is not None else True

        with admission.submission(self.backend, task_id, operation, ready_for_dispatch) as instance:
            with guard.hold(self.backend, operation_id=operation, task_id=task_id,
                            service_instance_id=instance, purpose='submit'):
                yield instance

    def protect_prompt(self, kind, task_id, prompt_id, instance):
        thermal_monitor.register(self.backend, kind, task_id, prompt_id, instance)

    def fetching(self, task_id):
        return guard.hold(self.backend, task_id=task_id,
                          service_instance_id=admission.instance_id(self.backend), purpose='fetch')

    def ticket(self, task_id, *, remove=False):
        guard.ticket(self.backend, task_id, remove=remove)

    def retired(self, instance):
        return admission.retired(self.backend, instance)

    def invalidate(self, state, reason):
        return admission.invalidate(self.backend, state, reason)
