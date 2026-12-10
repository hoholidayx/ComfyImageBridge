"""Compose the same durable queues and workflow runners for both host deployments."""
from ..workflows.image_jobs.service import ImageJobs


def image_queue(api, environment):
    return ImageJobs(api, environment=environment,
                     wait_for_environment=api.settings['environment_monitor']['auto_start'])


def native_queue(api, environment, *, retake=True):
    if not api.settings['omni']['enabled']:
        return None
    from ..gateway.native.jobs import Jobs
    from ..workflows.h3_omni.runner import OmniRunner
    runners = [OmniRunner(api)]
    if retake or api.settings['omni']['multiref_enabled']:
        from ..workflows.h3_omni.multiref import OmniMultirefRunner
        runners.append(OmniMultirefRunner(api))
    if retake:
        from ..workflows.h3_omni.retake import RetakeRunner
        runners.append(RetakeRunner(api))
    wait = api.settings['wait_timeout'] if api.settings['environment_monitor']['auto_start'] else None
    return Jobs(api.data, runners, api.settings['gateway']['max_pending_tasks'],
                environment=environment, environment_timeout=wait, thermal_timeout=api.settings['wait_timeout'],
                accepting=getattr(api.runtime, 'accepting', api.runtime.fetching))
