"""Minimal native Windows HTTP/MCP entry point. No service manager or second Comfy."""
from functools import partial
from urllib.parse import urlsplit

from ..api import WorkflowAPI
from ..gateway.app import create_app
from ..gateway.dispatch import dispatch_tick
from ..shared.queues import image_queue, native_queue
from ..settings import bridge_base_url, gateway_clients, load_settings, mcp_listen
from ..task_status.comfy import ComfyEvents


def build(root):
    settings = load_settings(root)
    host, port = mcp_listen(settings)
    if host != '127.0.0.1':
        raise ValueError('Minimal Windows endpoint binds 127.0.0.1 only; use an SSH tunnel for LAN clients')
    if settings.get('tts', {}).get('enabled'):
        raise ValueError('Windows does not implement Breeze TTS')
    if settings['omni']['av_references_enabled'] or settings['omni'].get('retake_profiles'):
        raise ValueError('Windows does not provide AV reference validation or retake')
    url = bridge_base_url(settings)
    if port == (urlsplit(url).port or 80):
        raise ValueError('Windows Bridge and ComfyUI must use different ports')
    api = WorkflowAPI(root=root, base_url=url)
    images = image_queue(api, None)
    native = native_queue(api, None, retake=False)
    clients = gateway_clients(root, settings) if native is not None else None
    feed = ComfyEvents(api.client.base_url, api.data, [images.store.database] +
                       ([native.store.database] if native else []), api.runtime.instance)
    images.progress_feed = feed
    if native:
        for runner in native.runners.values():
            runner.progress_feed = feed
    tick = partial(dispatch_tick, images, native)
    run = partial(images.run, worker_lifespan=feed.running, tick=tick)
    opt = settings['openai_images']
    return create_app(images, host=host, port=port, run_worker=run, native_jobs=native,
                      clients=clients, openai_images_wait=opt['wait_timeout_seconds'] if opt['enabled'] else None)


def create_managed_app(root, base_url, *, host, port):
    settings = load_settings(root)
    if (host, port) != mcp_listen(settings) or base_url != bridge_base_url(settings):
        raise ValueError('Windows HTTP frontend must use the endpoints in the deployment config')
    return build(root)


def main(argv=None):
    """Foreground entry point for the same image MCP and HTTP API."""
    import argparse
    from pathlib import Path
    import uvicorn
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--transport', choices=['streamable-http'], default='streamable-http')
    args = parser.parse_args(argv)
    cfg = load_settings(args.root)
    host, port = mcp_listen(cfg)
    uvicorn.run(build(args.root), host=host, port=port, workers=1, lifespan='on', proxy_headers=False,
                access_log=False, limit_concurrency=8)
