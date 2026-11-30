"""Bind generation to the Ubuntu admission gate, render evidence and inhibitor."""
from contextlib import contextmanager
import uuid

from ..backend import BackendUnavailable
from .comfyui import admission, readiness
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
    def submitting(self, task_id, readiness):
        operation = str(uuid.uuid4())
        with admission.submission(self.backend, task_id, operation, readiness) as instance:
            with guard.hold(self.backend, operation_id=operation, task_id=task_id,
                            service_instance_id=instance, purpose='submit'):
                yield instance

    def fetching(self, task_id):
        return guard.hold(self.backend, task_id=task_id,
                          service_instance_id=admission.instance_id(self.backend), purpose='fetch')

    def ticket(self, task_id, *, remove=False):
        guard.ticket(self.backend, task_id, remove=remove)

    def retired(self, instance):
        return admission.retired(self.backend, instance)

    def invalidate(self, state, reason):
        return admission.invalidate(self.backend, state, reason)
