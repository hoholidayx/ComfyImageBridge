"""Compose the same durable queues and workflow runners for both host deployments."""
from ..workflows.image_jobs.service import ImageJobs
from ..workflows.video import DWD_MODEL, OMNI_MODEL


def image_queue(api, environment):
    return ImageJobs(api, environment=environment,
                     wait_for_environment=api.settings['environment_monitor']['auto_start'])


def native_queue(api, environment, *, retake=True):
    from ..gateway.native.jobs import Jobs
    from ..gateway.native.video import VideoModels
    from ..platforms import host

    runners = []
    models = []
    disabled = {}
    if api.settings['omni']['enabled']:
        from ..workflows.h3_omni.model import OmniModel
        from ..workflows.h3_omni.runner import OmniRunner
        guided = OmniRunner(api)
        runners.append(guided)
        multiref = None
        retake_runner = None
        if retake or api.settings['omni']['multiref_enabled']:
            from ..workflows.h3_omni.multiref import OmniMultirefRunner
            multiref = OmniMultirefRunner(api)
            runners.append(multiref)
        if retake:
            from ..workflows.h3_omni.retake import RetakeRunner
            retake_runner = RetakeRunner(api)
            runners.append(retake_runner)
        motion = None
        if api.settings['omni'].get('motion', {}).get('enabled'):
            from ..workflows.h3_omni.motion.runner import MotionRunner
            motion = MotionRunner(api)
            runners.append(motion)
        models.append(OmniModel(guided, multiref, retake_runner, motion))
    else:
        disabled[OMNI_MODEL] = 'H3 Omni is disabled in this deployment'
    if api.settings.get('h3_dwd', {}).get('enabled'):
        from ..workflows.h3_dwd.runner import DwdRunner
        dwd = DwdRunner(api)
        runners.append(dwd)
        models.append(dwd)
    else:
        disabled[DWD_MODEL] = ('H3 DWD is disabled in this deployment' if host.supports_dwd
                                     else 'H3 DWD has no tested resource profiles on this platform')
    if not runners:
        return None

    wait = api.settings['wait_timeout'] if api.settings['environment_monitor']['auto_start'] else None
    return Jobs(api.data, runners, api.settings['gateway']['max_pending_tasks'],
                environment=environment, environment_timeout=wait, thermal_timeout=api.settings['wait_timeout'],
                accepting=api.runtime.accepting, video_models=VideoModels(models, disabled))
