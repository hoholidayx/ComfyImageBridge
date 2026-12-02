"""Dispatch durable Qwen and H3 jobs independently of client connections."""
import argparse
from contextlib import contextmanager
from functools import partial
import os
import signal
from threading import Event

from ..api import WorkflowAPI
from ..operations.bridge.worker_control import WorkerControl
from ..operations.environment_monitor import EnvironmentMonitor, EnvironmentView
from ..operations.maintenance.cleanup import automatic_cleanup
from ..operations.process_identity import identity
from ..settings import bridge_base_url, load_settings, module_root
from ..workflows.image_jobs.service import ImageJobs, worker_lock


def image_queue(api):
    return ImageJobs(api, environment=EnvironmentView(api.data),
                     wait_for_environment=api.settings['environment_monitor']['auto_start'])


def native_queue(api):
    if not api.settings['omni']['enabled']:
        return None
    from .native.jobs import Jobs
    from ..workflows.h3_omni.multiref import OmniMultirefRunner
    from ..workflows.h3_omni.runner import OmniRunner

    wait = api.settings['wait_timeout'] if api.settings['environment_monitor']['auto_start'] else None
    return Jobs(api.data, [OmniRunner(api), OmniMultirefRunner(api)], api.settings['gateway']['max_pending_tasks'],
                environment=EnvironmentView(api.data), environment_timeout=wait,
                thermal_timeout=api.settings['wait_timeout'])


def run_worker(root, stop):
    settings = load_settings(root)
    base_url = bridge_base_url(settings)
    control = WorkerControl(root, settings)
    with worker_lock(control.lock_file.parent):
        control.record('starting')
        api = WorkflowAPI(root=root, base_url=base_url)
        images = image_queue(api)
        native = native_queue(api)
        from .dispatch import dispatch_tick
        tick = partial(dispatch_tick, images, native)

        def pending():
            times = [images.store.latest_pending_created()]
            if native is not None:
                times.append(native.store.latest_pending_created())
            return max((created for created in times if created is not None), default=None)

        @contextmanager
        def lifespan():
            with automatic_cleanup(api):
                monitor = EnvironmentMonitor(api, identity(os.getpid()), pending)
                control.record('stopping' if stop.is_set() else 'running')
                with monitor.running():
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
