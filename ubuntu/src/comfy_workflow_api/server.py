"""Run the Bridge HTTP service and its shared image worker."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from functools import partial
import os
import signal
from threading import Event, Thread
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route
import uvicorn

from .image_jobs import ImageJobs
from .mcp_server import MCP_PATH, create_mcp_app
from .operations.mcp_listener import mcp_bind_host
from .settings import load_settings, mcp_listen, module_root


SERVICE = 'comfy-image-mcp'


class _CheckHTTPHeaders:
    """Apply exact Host and Origin validation to all service routes."""

    def __init__(self, app, *, hosts, origins):
        self.app = app
        self.hosts = frozenset(value.encode('ascii') for value in hosts)
        self.origins = frozenset(value.encode('ascii') for value in origins)

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            headers = scope['headers']
            hosts = [value for name, value in headers if name == b'host']
            origins = [value for name, value in headers if name == b'origin']
            if len(hosts) != 1 or hosts[0] not in self.hosts:
                return await PlainTextResponse('Invalid Host header', status_code=421)(scope, receive, send)
            if len(origins) > 1 or (origins and origins[0] not in self.origins):
                return await PlainTextResponse('Invalid Origin header', status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)


def create_app(jobs, *, host, port, run_worker=None, native_jobs=None, clients=None, openai_images_wait=None):
    """Assemble the HTTP routes and manage their shared worker."""
    if run_worker is None:
        run_worker = jobs.run
    hosts = [f'{host}:{port}']
    if port == 80:
        hosts.append(host)
    origins = [f'http://{authority}' for authority in hosts]
    worker = None
    stop = Event()

    def worker_ready():
        return worker is not None and worker.is_alive() and not stop.is_set()

    async def health(_request):
        healthy = worker_ready()
        return JSONResponse({'status': 'ok' if healthy else 'unavailable', 'pid': os.getpid(), 'service': SERVICE},
                            status_code=200 if healthy else 503)

    mcp_app = create_mcp_app(jobs, name=SERVICE, worker_ready=worker_ready, hosts=hosts, origins=origins)

    @asynccontextmanager
    async def lifespan(_application):
        nonlocal worker
        async with mcp_app.router.lifespan_context(mcp_app):
            stop.clear()
            worker = Thread(target=run_worker, args=(stop,), name='bridge-jobs')
            worker.start()
            try:
                yield
            finally:
                stop.set()
                await asyncio.to_thread(worker.join)

    routes = [
        Route('/healthz', health, methods=['GET']),
        Route(MCP_PATH, mcp_app),
    ]
    if openai_images_wait is not None:
        from .openai_images import routes as openai_images_routes
        routes.extend(openai_images_routes(jobs, worker_ready, wait_timeout=openai_images_wait))
    if native_jobs is not None:
        from .gateway.http import routes as native_routes
        routes.extend(native_routes(native_jobs, clients, worker_ready))
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(_CheckHTTPHeaders, hosts=hosts, origins=origins)
    return app


def create_managed_app(root, base_url, *, host, port):
    from .api import WorkflowAPI
    from .operations.maintenance import automatic_cleanup

    api = WorkflowAPI(root=root, base_url=base_url)
    jobs = ImageJobs(api)
    worker_lifespan = partial(automatic_cleanup, api)
    run_worker = partial(jobs.run, worker_lifespan=worker_lifespan)
    openai_images = api.settings['openai_images']
    openai_images_wait = openai_images['wait_timeout_seconds'] if openai_images['enabled'] else None
    native_jobs = clients = None
    if api.settings['omni']['enabled']:
        from .gateway.jobs import Jobs
        from .settings import gateway_clients
        from .workflows.h3_omni.multiref import OmniMultirefRunner
        from .workflows.h3_omni.runner import OmniRunner

        clients = gateway_clients(root, api.settings)
        runners = [OmniRunner(api), OmniMultirefRunner(api)]
        native_jobs = Jobs(api.data, runners, api.settings['gateway']['max_pending_tasks'])
        run_worker = partial(jobs.run, worker_lifespan=worker_lifespan, tick=partial(native_jobs.tick, jobs))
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


if __name__ == '__main__':
    main()
