from pathlib import Path
from comfy_workflow_api import WorkflowAPI

root = Path(__file__).resolve().parents[1]
api = WorkflowAPI(root)
for alias in api.list_workflows()["registered"]:
    for profile in ("chatr", "quality"):
        api._snapshot(alias, profile)
print("UNI snapshot integrity checks passed")
