"""Public SDK configured for the configured generation backend."""
from .backend import OutputUnavailable
from .generation import WorkflowRuns

__all__ = ["WorkflowAPI", "OutputUnavailable"]


class WorkflowAPI(WorkflowRuns):
    def __init__(self, root=None, base_url=None, client=None, *, runtime_factory=None):
        if runtime_factory is None:
            from .platforms import host
            runtime_factory = host.runtime
        super().__init__(root, base_url, client, runtime_factory)

    def cleanup(self, dry_run=False):
        from .operations.maintenance.cleanup import cleanup
        return cleanup(self, dry_run=dry_run)
