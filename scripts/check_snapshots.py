"""Validate both UNI profiles without loading a deployment config or runtime."""
from pathlib import Path
from tempfile import TemporaryDirectory

from comfy_workflow_api.workflows.qwen_uni.compiler import WORKFLOWS
from comfy_workflow_api.workflows.qwen_uni.contract import SAMPLING
from comfy_workflow_api.workflows.qwen_uni.snapshots import read_snapshot

root = Path(__file__).resolve().parents[1]
with TemporaryDirectory() as temporary:
    for alias in WORKFLOWS:
        for model in SAMPLING:
            read_snapshot(root, Path(temporary), alias, model)
print("UNI snapshot integrity checks passed")
