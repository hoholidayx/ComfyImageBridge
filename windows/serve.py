"""Native Windows Bridge foreground launcher; use bridge.ps1 for detached operation."""
import argparse
import logging
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
BUNDLE = HERE.parent
sys.path.insert(0, str(BUNDLE / 'ubuntu' / 'src'))


def main():
    if os.name != 'nt':
        raise SystemExit('This is the Windows deployment entry point')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--log', type=Path)
    args = parser.parse_args()
    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = args.log.open('a', encoding='utf-8', buffering=1)
    os.environ['COMFY_BRIDGE_CONFIG'] = str(args.config.resolve(strict=True))
    from comfy_workflow_api.platforms.windows_gateway import build
    from comfy_workflow_api.settings import mcp_listen, load_settings
    from comfy_workflow_api.storage import write_json, try_file_lock, read_json
    import time
    import uuid
    import uvicorn
    from threading import Thread
    root = BUNDLE / 'ubuntu'
    cfg = load_settings(root)
    host, port = mcp_listen(cfg)
    data = Path(cfg['data_dir'])
    data.mkdir(parents=True, exist_ok=True)
    with try_file_lock(data / 'windows-server.lock') as lock:
        if lock is None:
            raise SystemExit('A Bridge already owns this data directory')
        app = build(root)
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, workers=1, lifespan='on',
                                               proxy_headers=False, access_log=False, limit_concurrency=8))
        identity = {'pid': os.getpid(), 'instance': str(uuid.uuid4()), 'host': host, 'port': port}
        record = data / 'windows-server.json'
        stop = data / 'windows-stop.json'
        def watch_stop():
            while not server.should_exit:
                try:
                    if read_json(stop) == identity:
                        server.should_exit = True
                        return
                except (OSError, ValueError):
                    pass
                time.sleep(.25)
        write_json(record, identity)
        Thread(target=watch_stop, daemon=True).start()
        try:
            server.run()
        finally:
            server.should_exit = True
            if stop.exists() and read_json(stop) == identity:
                stop.unlink(missing_ok=True)
            record.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
