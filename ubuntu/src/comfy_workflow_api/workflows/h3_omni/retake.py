"""One continuous shot conditioned on its complete reference video."""
from ...backend import BackendUnavailable, WorkflowRejected
from ...settings import service_paths
from .compiler import compile_guided_graph, default_resolution, normalize_resolution
from .inputs import decode_media_reference, decode_omni_pngs, max_input_bytes, validate_references
from .multiref import attach_media
from .reference_media import (ReferenceInspectorUnavailable, audio_rate, retake_audio_bytes, retake_video_bytes,
                              verify_reference_mp4, verify_reference_wav)
from .runner import OmniRunner, main


def normalize(payload):
    required = {'prompt', 'mode', 'target_frames', 'reference_images', 'reference_videos'}
    optional = {'first_frame', 'last_frame', 'reference_audios', 'resolution'}
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - optional:
        raise ValueError('Expected retake mode, prompt, target_frames, reference_images and reference_videos')
    prompt, frames, mode = payload['prompt'], payload['target_frames'], payload['mode']
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        raise ValueError('Retake requires a prompt of 1–8000 characters')
    if type(frames) is not int or not 96 <= frames <= 360:
        raise ValueError('Retake target_frames must be 96–360 at 24 fps')
    if mode not in ('recreate', 'transfer') or (mode == 'recreate' and not {'first_frame', 'last_frame'} <= payload.keys()):
        raise ValueError('Recreate requires first and last guides; transfer accepts optional target guides')
    references = payload['reference_images']
    if not isinstance(references, list) or len(references) != 1:
        raise ValueError('Retake requires one subject or midpoint reference image')
    video = decode_media_reference(payload['reference_videos'], 'MP4', retake_video_bytes)
    if video is None:
        raise ValueError('Retake requires the complete selected video')
    inputs = {'reference_mp4': video}
    audio = decode_media_reference(payload.get('reference_audios', []), 'WAV', retake_audio_bytes)
    if audio is not None:
        verify_reference_wav(audio, samples=round(frames * audio_rate / 24))
        inputs['reference_wav'] = audio
    validate_references(prompt, 1, has_video=True, has_audio=audio is not None)
    pictures = {role: payload[key] for key, role in (('first_frame', 'first_png'), ('last_frame', 'last_png'))
                if key in payload}
    pictures['reference_png_0'] = references[0]
    if not all(isinstance(value, str) for value in pictures.values()):
        raise ValueError('Retake images must be base64 PNGs')
    decoded = decode_omni_pngs(pictures.values(), max_total_bytes=max_input_bytes - sum(map(len, inputs.values())))
    inputs.update(zip(pictures, decoded, strict=True))
    return {'prompt': prompt.strip(), 'mode': mode, 'target_frames': frames, **normalize_resolution(payload)}, inputs


class RetakeRunner(OmniRunner):
    workflow = 'h3-omni-retake-v1'
    normalize = staticmethod(normalize)

    def __init__(self, api):
        super().__init__(api)
        self.compatible_versions = (self.version,)
        self.profiles = api.settings['omni'].get('retake_profiles', [])

    def check_admission(self, payload):
        if not self.profiles:
            raise WorkflowRejected('unknown_workflow', 'H3 Omni retake has no enabled hardware-tested profiles')
        resolution = payload.get('resolution', default_resolution)
        frames = payload['target_frames']
        if not any(item['resolution'] == resolution and item['min_frames'] <= frames <= item['max_frames']
                   for item in self.profiles):
            raise WorkflowRejected('invalid_request', f'Retake {resolution}, {frames} frames is not enabled on this Bridge')

    def validate_submission(self, payload, inputs):
        super().validate_inputs(inputs)
        comfy, _, _ = service_paths(self.api.root, self.api.settings)
        try:
            verify_reference_mp4(inputs['reference_mp4'], comfy / '.venv/bin/python', frames=payload['target_frames'])
        except ReferenceInspectorUnavailable as exc:
            raise BackendUnavailable(str(exc)) from exc

    def compile_task(self, job, payload, paths):
        subject = paths['reference_png_0']
        frames = payload['target_frames']
        padding = (5 - frames) % 17
        graph = compile_guided_graph(job['task_id'], payload['prompt'], job['seed'],
                                     paths.get('first_png', subject), paths.get('last_png', subject),
                                     [subject], resolution=payload.get('resolution', default_resolution))
        graph['1000']['inputs']['image'] = subject
        graph['136']['inputs']['length'] = frames + padding
        conditioning = ['136', 0]
        for role, loader, guide, index in (('first_png', '1090', '1100', 0), ('last_png', '1091', '1101', frames - 1)):
            if role in paths:
                graph[guide]['inputs'].update(positive=conditioning, frame_idx=index)
                conditioning = [guide, 0]
            else:
                del graph[loader], graph[guide]
        graph['126']['inputs']['conditioning'] = conditioning
        attach_media(graph, paths['reference_mp4'], paths.get('reference_wav'))
        if padding:
            # H3 rounds reference length down. Extend only the final pose, then keep the original delivery window.
            graph['1140'] = {'class_type': 'ImageFromBatch', 'inputs': {'image': ['1121', 0], 'batch_index': frames - 1, 'length': 1}}
            graph['1141'] = {'class_type': 'RepeatImageBatch', 'inputs': {'image': ['1140', 0], 'amount': padding}}
            graph['1142'] = {'class_type': 'ImageBatch', 'inputs': {'image1': ['1121', 0], 'image2': ['1141', 0]}}
            graph['136']['inputs']['ref_videos.ref_video_0'] = ['1142', 0]
        graph['1150'] = {'class_type': 'ImageFromBatch', 'inputs': {'image': ['122', 0], 'batch_index': 0, 'length': frames}}
        graph['1151'] = {'class_type': 'TrimAudioDuration', 'inputs': {'audio': ['121', 0], 'start_index': 0.0, 'duration': frames / 24}}
        graph['130']['inputs'].update(images=['1150', 0], audio=['1151', 0])
        return graph


if __name__ == '__main__':
    main(RetakeRunner)
