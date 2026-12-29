"""Public image model IDs and sampling implementations shared by both protocols."""
from ..backend import WorkflowRejected
from ..platforms import host
from . import h3_image
from .h3_image import backend as h3
from .image_contract import DEFAULT_OUTPUT_SIDE
from .qwen_uni import compiler, contract, pose, sampling
from .qwen_uni import seed_policy as qwen_seeds
from .qwen_uni.contract import CHATR, DEFAULT_REFERENCE_RESOLUTION, EDIT_WORKFLOW, QWEN


def edit_encoder_enabled(workflow, settings):
    return (host.edit_encoder is not None and workflow == EDIT_WORKFLOW
            and settings.get('qwen_image', {}).get('scoped_edit_miopen', False))


def enabled_models(settings):
    models = (CHATR, QWEN) if contract.default_model(settings) == CHATR else (QWEN, CHATR)
    return (*models, h3_image.MODEL) if settings['h3_image']['enabled'] else models


def seed_policy(workflow):
    return 'provided_or_random' if workflow == h3_image.MODEL else qwen_seeds.seed_policy(workflow)


def validate_pose_control(workflow, pose_control):
    if type(pose_control) is not bool:
        raise WorkflowRejected('invalid_request', 'pose_control must be a boolean')
    if pose_control and workflow == h3_image.MODEL:
        raise WorkflowRejected('invalid_request', f'{workflow} does not support pose_control=true (PoseStudio).',
                               details={'field': 'pose_control', 'model': workflow})


def prepare_request(workflow, request, settings, *, choose_seed=True, exclusions=(), chatr_backend=None):
    request = request.copy()
    pose_control = request.pop('pose_control', False)
    validate_pose_control(workflow, pose_control)
    if workflow == h3_image.MODEL:
        return h3.prepare(request, settings['h3_image'], choose_seed=choose_seed)
    request = {'model': contract.default_model(settings), **request}
    effective = (qwen_seeds.prepare_request(request, workflow, exclude_seeds=exclusions, settings=settings)
                 if choose_seed else contract.normalize(request, workflow, settings=settings))
    if workflow == EDIT_WORKFLOW:
        effective.setdefault('output_size', {'mode': 'follow_image'})
        effective.setdefault('reference_resolution', DEFAULT_REFERENCE_RESOLUTION)
        if pose_control and pose.supports_pose_control(
                workflow, effective['model'], chatr_backend or contract.chatr_backend(settings),
                len(effective.get('images', []))):
            effective['pose_control'] = True
    else:
        effective.setdefault('output_size', {'mode': 'explicit', 'width': DEFAULT_OUTPUT_SIDE,
                                             'height': DEFAULT_OUTPUT_SIDE})
    return effective


def compile_graph(workflow, snapshot, request, uploaded=None, prefix='comfy-workflow-api/preview', *, settings=None):
    build = h3.compile_graph if workflow == h3_image.MODEL else compiler.compile_prepared
    graph = build(workflow, snapshot, request, uploaded, prefix)
    if edit_encoder_enabled(workflow, settings or {}):
        for node in graph.values():
            if node['class_type'] == 'TextEncodeQwenImage21':
                node['class_type'] = host.edit_encoder
    return graph


def execution_settings(workflow, graph, request):
    if workflow == h3_image.MODEL:
        return h3.sampling_configuration(graph, request), {k: graph[k] for k in ('model', 'clip', 'vae')}
    return sampling.configuration(graph, request), {
        k: graph[k] for k in ('451', '453', '454', '479', pose.POSE_NODE, '469', '495', '496') if k in graph
    }
