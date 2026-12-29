import argparse
import json
import sys
from pathlib import Path
from .backend import BackendContext


def main():
    parser = argparse.ArgumentParser(description="ComfyUI 工作流 SDK/CLI")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--base-url")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("health", "list-workflows", "sync-workflows"):
        commands.add_parser(command)
    cleanup = commands.add_parser('cleanup')
    cleanup.add_argument('--dry-run', action='store_true')
    guard = commands.add_parser('sleep-guard')
    guard.add_argument('action', choices=['start', 'stop', 'restart', 'status'])
    guard.add_argument('--force', action='store_true')
    for command in ("compile", "submit", "run"):
        p = commands.add_parser(command)
        p.add_argument("workflow")
        p.add_argument("--request", type=Path, required=True,
                       help='请求 JSON。"pose_control": true 显式请求 PoseStudio。Bridge 不识别深度图，'
                            '仅在 ChatR Omni v0.2 的双参考编辑中启用。H3 Image 拒绝 true。')
        if command == "run":
            p.add_argument("--timeout", type=float)
    for command in ("status", "wait", "fetch", "cancel"):
        p = commands.add_parser(command)
        p.add_argument("task_id")
        if command == "wait":
            p.add_argument("--timeout", type=float)
    args = parser.parse_args()
    try:
        result = dispatch(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"error": {"type": type(exc).__name__, "message": str(exc)}}, ensure_ascii=False), file=sys.stderr)
        return 1


def dispatch(args):
    if args.command == 'sleep-guard':
        from .operations.power import guard as sleep_guard
        backend = BackendContext(args.root, args.base_url)
        if args.action == 'restart':
            sleep_guard.stop(backend, force=args.force)
            return sleep_guard.start(backend)
        if args.action == 'stop':
            return sleep_guard.stop(backend, force=args.force)
        return getattr(sleep_guard, args.action)(backend)
    if args.command == 'cleanup':
        from .operations.maintenance.cleanup import cleanup
        return cleanup(BackendContext(args.root, args.base_url), dry_run=args.dry_run)

    from .api import WorkflowAPI
    api = WorkflowAPI(args.root, args.base_url)
    if args.command in ("compile", "submit", "run"):
        path = args.request.resolve()
        kwargs = {"request_dir": path.parent}
        if args.command == "run":
            kwargs["timeout"] = args.timeout
        return getattr(api, args.command)(args.workflow, json.loads(path.read_text()), **kwargs)
    if args.command in ("status", "wait", "fetch", "cancel"):
        kwargs = {"timeout": args.timeout} if args.command == "wait" else {}
        return getattr(api, args.command)(args.task_id, **kwargs)
    return getattr(api, args.command.replace("-", "_"))()


if __name__ == "__main__":
    sys.exit(main())
