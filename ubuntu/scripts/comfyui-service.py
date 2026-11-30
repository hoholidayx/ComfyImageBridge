"""ComfyUI service management entry point."""
import os
from pathlib import Path

from comfy_workflow_api.operations.comfyui.manager import main


if __name__ == '__main__':
    root = os.environ.get('COMFY_WORKFLOW_HOME') or Path(__file__).resolve().parents[1]
    raise SystemExit(main(root))
