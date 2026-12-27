"""Minimal native Windows HTTP/MCP entry point. No service manager or second Comfy."""
import logging
from urllib.parse import urlsplit

from ..api import WorkflowAPI
from ..gateway.app import create_app
from ..gateway.dispatch import dispatch_tick
from ..shared.queues import image_queue, native_queue
from ..settings import bridge_base_url, load_settings, mcp_listen
from ..task_status.comfy import ComfyEvents


def build(root):
    settings = load_settings(root)
    host, port = mcp_listen(settings)
    if host == 'lan':
        raise ValueError('Set mcp.host to a LAN IPv4 address assigned to this Windows host')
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
    feed = ComfyEvents(api.client.base_url, api.data, [images.store.database] +
                       ([native.store.database] if native else []), api.runtime.instance)
    images.progress_feed = feed
    if native:
        for runner in native.runners.values():
            runner.progress_feed = feed

    def tick():
        dispatch_tick(images, native)
        api.runtime.idle.poll(native=native is not None)

    def run(stop):
        logging.getLogger('uvicorn.error').info('Windows ComfyUI auto_start=%s idle_stop_seconds=%s',
                                                api.runtime.comfy.auto, api.runtime.idle.seconds)
        images.run(stop, worker_lifespan=feed.running, tick=tick)

    return create_app(images, host=host, port=port, run_worker=run, native_jobs=native)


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
