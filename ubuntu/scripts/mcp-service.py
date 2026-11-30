"""Bridge process management entry point."""
from pathlib import Path

from comfy_workflow_api.operations.bridge.control import main


if __name__ == '__main__':
    raise SystemExit(main(Path(__file__).resolve().parents[1]))
