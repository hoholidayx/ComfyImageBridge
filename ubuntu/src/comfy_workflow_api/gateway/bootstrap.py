"""Configure the Bridge service and wire its protocol adapters to the worker."""
import argparse
from functools import partial
import signal
from urllib.parse import urlsplit

import uvicorn

from ..operations.bridge.listener import mcp_bind_host
from ..settings import load_settings, mcp_listen, module_root
from .app import create_app


def create_managed_app(root, base_url, *, host, port):
    from ..api import WorkflowAPI
    from ..operations.maintenance.cleanup import automatic_cleanup
    from ..workflows.qwen_uni.jobs.service import ImageJobs

    api = WorkflowAPI(root=root, base_url=base_url)
    jobs = ImageJobs(api)
    worker_lifespan = partial(automatic_cleanup, api)
    run_worker = partial(jobs.run, worker_lifespan=worker_lifespan)
    openai_images = api.settings['openai_images']
    openai_images_wait = openai_images['wait_timeout_seconds'] if openai_images['enabled'] else None
    native_jobs = clients = None
    if api.settings['omni']['enabled']:
        from .dispatch import dispatch_tick
        from .native.jobs import Jobs
        from ..settings import gateway_clients
        from ..workflows.h3_omni.multiref import OmniMultirefRunner
        from ..workflows.h3_omni.runner import OmniRunner

        clients = gateway_clients(root, api.settings)
        runners = [OmniRunner(api), OmniMultirefRunner(api)]
        native_jobs = Jobs(api.data, runners, api.settings['gateway']['max_pending_tasks'])
        run_worker = partial(jobs.run, worker_lifespan=worker_lifespan, tick=partial(dispatch_tick, jobs, native_jobs))
    return create_app(jobs, host=host, port=port, run_worker=run_worker, native_jobs=native_jobs, clients=clients,
                      openai_images_wait=openai_images_wait)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, help='Ubuntu deployment checkout with config and workflow snapshots')
    parser.add_argument('--host', help='Listen on lan or an explicit private or loopback IPv4 address')
    parser.add_argument('--port', type=int, help='Override the configured port')
    args = parser.parse_args(argv)
    root = module_root(args.root)
    try:
        settings = load_settings(root)
        base_url = settings['base_url']
        if not isinstance(base_url, str):
            raise ValueError('The Bridge service requires a configured loopback ComfyUI HTTP URL')
        target = urlsplit(base_url)
        if (target.scheme != 'http' or target.hostname not in ('127.0.0.1', 'localhost', '::1')
                or target.username is not None or target.query or target.fragment or target.port == 0):
            raise ValueError('The Bridge service requires a configured loopback ComfyUI HTTP URL')
        config = settings.get('mcp', {})
        if isinstance(config, dict):
            overrides = {name: value for name, value in (('host', args.host), ('port', args.port)) if value is not None}
            config = {**config, **overrides}
        host, port = mcp_listen({'mcp': config})
        host = mcp_bind_host(host)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    app = create_managed_app(root, base_url, host=host, port=port)
    uvicorn.run(app, host=host, port=port, workers=1,
                lifespan='on', access_log=False, proxy_headers=False, limit_concurrency=8)
