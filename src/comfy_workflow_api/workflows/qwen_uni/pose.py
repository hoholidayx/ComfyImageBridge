"""PoseStudio support for the pinned ChatR v0.2 edit graph."""
from ...backend import WorkflowRejected
from .contract import CHATR, CHATR_V02, EDIT_WORKFLOW

POSE_NODE = 'pose_lora'
POSE_LOADER = 'LoraLoaderModelOnly'
POSE_WEIGHT = 'VNCCS_QI2_PoseStudioV3.safetensors'
POSE_REFERENCE_COUNT = 2


def supports_pose_control(workflow, model, backend, reference_count):
    return (workflow == EDIT_WORKFLOW and model == CHATR and backend == CHATR_V02
            and reference_count == POSE_REFERENCE_COUNT)


def check_loader(client):
    try:
        field = client.request('/object_info/' + POSE_LOADER)[POSE_LOADER]['input']['required']['lora_name']
        choices = field[0] if isinstance(field[0], list) else field[1]['options']
        if not isinstance(choices, list) or POSE_WEIGHT not in choices:
            raise ValueError('PoseStudio is missing from the LoRA options')
    except (OSError, RuntimeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise WorkflowRejected('pose_control_unavailable',
                               f'{POSE_LOADER} must offer {POSE_WEIGHT} to enable PoseStudio') from exc
