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
        adapter = self.adapters.get(selected)
        if adapter is None:
            code = 'model_required' if selected is None else 'model_unavailable'
            message = self.disabled.get(selected, 'Select an enabled video model')
            raise JobError(400, code, f'{message}. Available models: {", ".join(self.adapters)}.',
                           details={'field': 'model', 'allowed': list(self.adapters)})
        try:
            return adapter.select(payload)
        except WorkflowRejected as exc:
            raise JobError(400, exc.code, str(exc), details=exc.details) from exc
