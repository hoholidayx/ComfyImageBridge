"""Run the GPU dispatcher and independent CPU audio lane beyond client lifetimes."""
import argparse
from contextlib import contextmanager, nullcontext
from functools import partial
from importlib.util import find_spec
import logging
import os
import signal
from threading import Event

from ..api import WorkflowAPI
from ..operations.bridge.worker_control import WorkerControl
from ..operations.comfyui import admission
from ..operations.environment_monitor import EnvironmentMonitor, EnvironmentView
from ..operations.maintenance.cleanup import automatic_cleanup
from ..operations.process_identity import identity
from ..queue_demand import startup_demand
from ..workflows.tts.service import TTSJobs, create_lane, quiesce_unavailable
from ..settings import bridge_base_url, load_settings, module_root
from ..task_status.comfy import ComfyEvents
from ..workflows.image_jobs.service import ImageJobs, worker_lock


def image_queue(api):
    return ImageJobs(api, environment=EnvironmentView(api.data),
                     wait_for_environment=api.settings['environment_monitor']['auto_start'])


def native_queue(api):
    if not api.settings['omni']['enabled']:
        return None
    from .native.jobs import Jobs
    from ..workflows.h3_omni.multiref import OmniMultirefRunner
    from ..workflows.h3_omni.retake import RetakeRunner
    from ..workflows.h3_omni.runner import OmniRunner

    wait = api.settings['wait_timeout'] if api.settings['environment_monitor']['auto_start'] else None
    return Jobs(api.data, [OmniRunner(api), OmniMultirefRunner(api), RetakeRunner(api)], api.settings['gateway']['max_pending_tasks'],
                environment=EnvironmentView(api.data), environment_timeout=wait,
                thermal_timeout=api.settings['wait_timeout'],
                accepting=getattr(api.runtime, 'accepting', api.runtime.fetching))


def run_worker(root, stop):
    settings = load_settings(root)
    base_url = bridge_base_url(settings)
    control = WorkerControl(root, settings)
    with worker_lock(control.lock_file.parent):
        control.record('starting')
        api = WorkflowAPI(root=root, base_url=base_url)
        images = image_queue(api)
        native = native_queue(api)
        databases = [images.store.database] + ([native.store.database] if native else [])
        feed = None
        if find_spec('websockets'):
            try:
                feed = ComfyEvents(base_url, api.data, databases, lambda: admission.instance_id(api))
            except OSError:
                logging.getLogger(__name__).warning('WebSocket identity unavailable; using queue/history observations')
        images.progress_feed = feed
        if native:
            for runner in native.runners.values():
                runner.progress_feed = feed
        tts = create_lane(api)
        control.tts_available = isinstance(tts, TTSJobs)
        if tts is None:
            # An explicit opt-out is a rollback. A *faulty* enabled configuration
            # must not discard previously accepted jobs; restore it to resume.
            quiesce_unavailable(api.data)
        from .dispatch import dispatch_tick
        tick = partial(dispatch_tick, images, native)

        def pending():
            with startup_demand(api.data, native=native is not None) as created:
                return created

        @contextmanager
        def lifespan():
            with automatic_cleanup(api):
                monitor = EnvironmentMonitor(api, identity(os.getpid()), pending)
                control.record('stopping' if stop.is_set() else 'running')
                with (monitor.running(), feed.running() if feed else nullcontext(),
                      tts.running(stop) if control.tts_available else nullcontext()):
                    try:
                        yield
                    finally:
                        control.record('stopping')

        images.run_locked(stop, worker_lifespan=lifespan, tick=tick)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    os.environ['COMFY_BRIDGE_CONFIG'] = args.config
    stop = Event()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    run_worker(module_root(args.root), stop)


if __name__ == '__main__':
    main()
