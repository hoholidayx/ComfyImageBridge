"""Configure the native stdio or Streamable HTTP frontend."""
import argparse
import asyncio
import os
import signal

from ..api import WorkflowAPI
from ..operations.bridge.listener import mcp_bind_host
from ..operations.bridge.worker_control import WorkerControl
from ..settings import bridge_base_url, gateway_clients, load_settings, mcp_listen, module_root
from .app import SERVICE, create_app
from .worker import image_queue, native_queue
from ..workflows.tts.service import create_lane


def create_managed_app(root, base_url, *, host, port):
    api = WorkflowAPI(root=root, base_url=base_url)
    if base_url != bridge_base_url(api.settings):
        raise ValueError('The HTTP frontend and its shared worker require the same configured ComfyUI URL')
    native = native_queue(api)
    clients = gateway_clients(root, api.settings) if native is not None else None
    images = api.settings['openai_images']
    return create_app(image_queue(api), host=host, port=port, shared_worker=WorkerControl(root, api.settings),
                      native_jobs=native, clients=clients, tts=create_lane(api),
                      openai_images_wait=images['wait_timeout_seconds'] if images['enabled'] else None)


async def serve_stdio(root, base_url):
    from .protocols.mcp import create_mcp_server
    from .protocols.stdio import run_stdio

    api = WorkflowAPI(root=root, base_url=base_url)
    control = WorkerControl(root, api.settings)
    await asyncio.to_thread(control.connect)
    server = create_mcp_server(image_queue(api), name=SERVICE, worker_ready=control.ready,
                               tts=create_lane(api), tts_ready=control.tts_ready)
    await run_stdio(server)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, help='Ubuntu deployment checkout with config and workflow snapshots')
    parser.add_argument('--transport', choices=('streamable-http', 'stdio'), default='streamable-http')
    parser.add_argument('--host', help='HTTP listener on lan or a private or loopback IPv4 address')
    parser.add_argument('--port', type=int, help='Override the configured HTTP port')
    args = parser.parse_args(argv)
    root = module_root(args.root)
    os.umask(0o077)
    try:
        settings = load_settings(root)
        base_url = bridge_base_url(settings)
        if args.transport == 'stdio':
            if args.host is not None or args.port is not None:
                parser.error('--host and --port apply only to streamable-http')
            asyncio.run(serve_stdio(root, base_url))
            return
        config = settings.get('mcp', {})
        if isinstance(config, dict):
            overrides = {name: value for name, value in (('host', args.host), ('port', args.port)) if value is not None}
            config = {**config, **overrides}
        host, port = mcp_listen({'mcp': config})
        host = mcp_bind_host(host)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    import uvicorn
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    uvicorn.run(create_managed_app(root, base_url, host=host, port=port), host=host, port=port, workers=1,
                lifespan='on', access_log=False, proxy_headers=False, limit_concurrency=8)
