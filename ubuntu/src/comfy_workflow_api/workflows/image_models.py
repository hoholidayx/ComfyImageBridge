"""Public image model IDs and sampling implementations shared by both protocols."""
from . import h3_image
from .h3_image import backend as h3
from .qwen_uni import compiler, sampling

QWEN = 'qwen-image-2.1'


def enabled_models(settings):
    return (QWEN, h3_image.MODEL) if settings['h3_image']['enabled'] else (QWEN,)


def compile_graph(workflow, snapshot, request, uploaded=None, prefix='comfy-workflow-api/preview'):
    build = h3.compile_graph if workflow == h3_image.MODEL else compiler.compile_graph
    return build(workflow, snapshot, request, uploaded, prefix)


def execution_settings(workflow, graph, request):
    if workflow == h3_image.MODEL:
        return h3.sampling_configuration(graph, request), {k: graph[k] for k in ('model', 'clip', 'vae')}
    return sampling.configuration(graph, request), {
        k: graph[k] for k in ('451', '453', '454', '479', '469', '495') if k in graph
    }
