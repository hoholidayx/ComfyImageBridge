"""PoseStudio support for the pinned ChatR v0.2 edit graph."""
from http.client import HTTPException
from json import JSONDecodeError

from ...backend import BackendUnavailable, WorkflowRejected
from ...client import APIError
from .contract import CHATR, CHATR_V02, EDIT_WORKFLOW

POSE_NODE = 'pose_lora'
POSE_LOADER = 'LoraLoaderModelOnly'
POSE_WEIGHT = 'VNCCS_QI2_PoseStudioV3.safetensors'
POSE_REFERENCE_COUNT = 2


def bypass_reason(workflow, model, backend, reference_count):
    if model != CHATR or backend != CHATR_V02:
        return 'requires_chatr_v02'
    if workflow != EDIT_WORKFLOW or reference_count != POSE_REFERENCE_COUNT:
        return 'requires_exactly_two_references'
    return None


def supports_pose_control(workflow, model, backend, reference_count):
    return bypass_reason(workflow, model, backend, reference_count) is None


def check_loader(client):
    try:
        info = client.request('/object_info/' + POSE_LOADER)
    except (APIError, OSError, HTTPException, JSONDecodeError) as exc:
        if isinstance(exc, APIError) and exc.status < 500 and exc.status not in (408, 429):
            raise
        raise BackendUnavailable('ComfyUI did not respond to the PoseStudio loader check') from exc

    try:
        field = info[POSE_LOADER]['input']['required']['lora_name']
        choices = field[0] if isinstance(field[0], list) else field[1]['options']
        if not isinstance(choices, list) or POSE_WEIGHT not in choices:
            raise ValueError('PoseStudio is missing from the LoRA options')
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise WorkflowRejected('pose_control_unavailable',
                               f'{POSE_LOADER} must offer {POSE_WEIGHT} to enable PoseStudio') from exc
