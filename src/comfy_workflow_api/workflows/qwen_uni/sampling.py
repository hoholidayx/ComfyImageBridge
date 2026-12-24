"""Capture the effective settings from the submitted uni graph."""

CHATR_SAMPLER = {'sampler_name': 'er_sde', 'scheduler': 'simple', 'denoise': 1}
NATIVE_SAMPLER = {'sampler_name': 'euler', 'scheduler': 'simple', 'denoise': 1}
CHATR_FLUX_SHIFT = {'max_shift': 0.6935483870967742, 'base_shift': 0.5}


def configuration(graph, request):
    sampler = graph['458']
    inputs = sampler['inputs']
    return {'model': request['model'], 'preset': request['preset'], 'sampler_class': sampler['class_type'],
            'use_lora': graph['485']['inputs']['switch'] if '485' in graph else '479' in graph,
            **{key: inputs[key] for key in ('steps', 'cfg', 'seed', 'sampler_name', 'scheduler', 'denoise')}}
