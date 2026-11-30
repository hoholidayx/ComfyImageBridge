"""Run the Bridge HTTP service and its shared image worker."""
import asyncio
from contextlib import asynccontextmanager
import os
from threading import Event, Thread

from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from .protocols.mcp import MCP_PATH, create_mcp_app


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
        from .protocols.openai_images import routes as openai_images_routes
        routes.extend(openai_images_routes(jobs, worker_ready, wait_timeout=openai_images_wait))
    if native_jobs is not None:
        from .protocols.native_http import routes as native_routes
        routes.extend(native_routes(native_jobs, clients, worker_ready))
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(_CheckHTTPHeaders, hosts=hosts, origins=origins)
    return app
