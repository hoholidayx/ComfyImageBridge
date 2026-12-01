"""Dispatch durable Qwen and H3 jobs independently of client connections."""
import argparse
from contextlib import contextmanager
from functools import partial
import os
import signal
from threading import Event

from ..api import WorkflowAPI
from ..operations.bridge.worker_control import WorkerControl
from ..operations.maintenance.cleanup import automatic_cleanup
from ..settings import bridge_base_url, load_settings, module_root
from ..workflows.qwen_uni.jobs.service import ImageJobs, worker_lock


def native_queue(api):
    if not api.settings['omni']['enabled']:
        return None
    from .native.jobs import Jobs
    from ..workflows.h3_omni.multiref import OmniMultirefRunner
    from ..workflows.h3_omni.runner import OmniRunner

    return Jobs(api.data, [OmniRunner(api), OmniMultirefRunner(api)], api.settings['gateway']['max_pending_tasks'])


def run_worker(root, stop):
    settings = load_settings(root)
    base_url = bridge_base_url(settings)
    control = WorkerControl(root, settings)
    with worker_lock(control.lock_file.parent):
        control.record('starting')
        api = WorkflowAPI(root=root, base_url=base_url)
        images = ImageJobs(api)
        native = native_queue(api)
        tick = None
        if native is not None:
            from .dispatch import dispatch_tick
            tick = partial(dispatch_tick, images, native)

        @contextmanager
        def lifespan():
            with automatic_cleanup(api):
                control.record('stopping' if stop.is_set() else 'running')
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
