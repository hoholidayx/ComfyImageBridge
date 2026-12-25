"""Resolve public video model selections to the native workflow registry."""
from ...backend import WorkflowRejected
from ...workflows.video import OMNI_MODEL
from .jobs import JobError


class VideoModels:
    def __init__(self, adapters, disabled):
        self.adapters = {adapter.model: adapter for adapter in adapters}
        self.disabled = disabled
        self.default = OMNI_MODEL if OMNI_MODEL in self.adapters else None

    def capabilities(self):
        return {'default_model': self.default, 'models': {
            name: adapter.capabilities() for name, adapter in self.adapters.items()},
            'disabled_models': self.disabled}

    def workflow(self, model, payload):
        selected = model if model is not None else self.default
        if selected is None:
            raise JobError(400, 'model_required', 'Select an enabled video model explicitly')
        adapter = self.adapters.get(selected)
        if adapter is None:
            raise JobError(400, 'model_unavailable', self.disabled.get(selected, 'Unknown video model'))
        try:
            return adapter.select(payload)
        except WorkflowRejected as exc:
            raise JobError(400, exc.code, str(exc), details=exc.details) from exc
