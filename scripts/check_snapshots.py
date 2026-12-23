"""Validate all UNI profiles without loading a deployment config or runtime."""
from pathlib import Path
from tempfile import TemporaryDirectory

from comfy_workflow_api.workflows.qwen_uni.compiler import WORKFLOWS
from comfy_workflow_api.workflows.qwen_uni.contract import CHATR, CHATR_BACKENDS, QWEN
from comfy_workflow_api.workflows.qwen_uni.snapshots import read_snapshot

root = Path(__file__).resolve().parents[1]
with TemporaryDirectory() as temporary:
    for alias in WORKFLOWS:
        read_snapshot(root, Path(temporary), alias, QWEN)
        for backend in CHATR_BACKENDS:
            read_snapshot(root, Path(temporary), alias, CHATR, backend)
print("UNI snapshot integrity checks passed")
