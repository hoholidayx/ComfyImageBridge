"""MCP access to existing native video jobs and direct MP4 downloads."""
import asyncio
from typing import Literal

import anyio
from pydantic import Field

from ...workflows.video.timing import max_duration, max_frames
from ...workflows.h3_omni.inputs import max_references
from ...workflows.h3_omni.model import REFERENCE_FIELDS
from ...workflows.video import DWD_MODEL, OMNI_MODEL
from ..native.jobs import JobError, request_key_pattern
from .mcp import UUID_PATTERN, _Arguments
from .mcp_slots import CallSlots


class Continuation(_Arguments):
    action: Literal['start', 'extend']
    chain_id: str | None = Field(default=None, pattern=UUID_PATTERN)
    parent_segment_id: str | None = Field(default=None, pattern=UUID_PATTERN)
    last_clip: bool = Field(default=False, description='Extend only. Set true for the final candidate.')


class FinalizeArguments(_Arguments):
    request_id: str = Field(pattern=f'^{request_key_pattern.pattern}$')
    chain_id: str = Field(pattern=UUID_PATTERN)
    segment_ids: list[str] = Field(min_length=2, description='Full ordered path from the first segment through last_clip.')


class Keyframe(_Arguments):
    frame: int = Field(strict=True, ge=1, description='Frame in the delivered segment, starting at 1.')
    image: str = Field(min_length=1, description='Raw base64 PNG.')


class SubmitArguments(_Arguments):
    keyframes: list[Keyframe] | None = Field(default=None, description=(
        'Omni Motion only. Anchor images at distinct delivered frames of this segment. Do not repeat a first or last guide.'))
    continuation: Continuation | None = Field(default=None, description=(
        'Omni silent sequence only. Start with references or any frame guide. Extend with chain_id and parent_segment_id, omit first_frame. '
        'Optional last_frame targets this segment’s last delivered frame. Omit for ordinary video.'))
    request_id: str = Field(pattern=f'^{request_key_pattern.pattern}$',
                            description='Unique key per clip across this Bridge. Prefer a UUID. Reuse only with identical inputs. Save the returned task_id separately.')
    model: str | None = None
    prompt: str = Field(min_length=1, max_length=8000)
    duration: float | None = Field(default=None, strict=True, gt=0, le=max_duration,
                                   description='Seconds at 24 fps, rounded up to 5 + 17k frames (10 s delivers 243 frames). Omit both timing fields for 124 frames.')
    frames: int | None = Field(default=None, strict=True, ge=1, le=max_frames,
                               description='Requested frames instead of duration. Rounded up to 5 + 17k, without trimming.')
    first_frame: str | None = Field(default=None, description='First-frame guide, raw base64 PNG. Can be used alone.')
    last_frame: str | None = Field(default=None, description='Last-frame guide, raw base64 PNG. Can be used alone or with first_frame.')
    generate_audio: bool = Field(default=True, examples=[True], description=(
        'DWD only. Omit or use true for a generated 32 kHz stereo soundtrack. Use false for an MP4 without an audio stream.'
    ))
    reference_images: list[str] | None = Field(default=None, max_length=max_references, description=(
        'Omni only. Ordered raw base64 PNGs. <Picture 1> is the first independent reference. Frame guides use separate slots.'
    ))
    reference_videos: list[str] | None = Field(default=None, max_length=1,
                                               description='One base64 MP4 where Omni AV references are enabled.')
    reference_audios: list[str] | None = Field(default=None, max_length=1,
                                               description='One base64 WAV where Omni AV references are enabled.')
    resolution: str | None = Field(default=None, max_length=24, description=(
        'Explicit width x height, e.g. 720x1280. On measured image routes use at most 921600 pixels per output frame. Overrides aspect_ratio. '
        'See video_capabilities for defaults and the receipt for actual_resolution.'
    ))
    aspect_ratio: str | None = Field(default=None, max_length=9,
                                   description='Target ratio for the default ~480p output on measured routes, e.g. 9:16.')
    mode: Literal['recreate', 'transfer'] | None = Field(default=None, description=(
        'Omni retake only. Requires target_frames, one reference image and one reference video. Recreate also needs both frame guides.'
    ))
    target_frames: int | None = Field(default=None, ge=96, le=360, description='Omni retake only. Omit for ordinary clips.')


class TaskArguments(_Arguments):
    task_id: str = Field(pattern=UUID_PATTERN, description='Use the task_id returned by video_submit, distinct from request_id.')


def submission_schema(capabilities):
    models = capabilities['models']
    omni = models.get(OMNI_MODEL, {})
    modes = omni.get('modes', {})
    retake = 'retake' in modes
    schema = SubmitArguments.model_json_schema()
    fields = schema['properties']
    descriptions = []
    if omni:
        inputs = 'frame guides or independent references, alone or combined' if 'references' in modes else 'one or both frame guides'
        descriptions.append(f'Omni: {omni["steps"]} steps, {inputs}.')
    if DWD_MODEL in models:
        descriptions.append(f'DWD: {models[DWD_MODEL]["steps"]} steps, first_frame and/or last_frame only.')
    fields['model'] = {'type': 'string', 'enum': list(models), 'description': ' '.join(descriptions)}
    if capabilities['default_model'] is None:
        schema['required'].append('model')
    else:
        fields['model']['default'] = capabilities['default_model']

    motion = omni.get('continuation', {}).get('enabled')
    if not motion:
        del fields['continuation'], fields['keyframes']
        schema.pop('$defs', None)
    else:
        fields['duration']['description'] = 'Seconds per request, up to 10. Ordinary clips round up. Motion clips report trimmed duration.'
        fields['frames']['description'] = 'Requested frames. For Motion check sampling_frames and trimmed frames.'
    if not any('max_frames' in model for model in models.values()):
        del fields['duration'], fields['frames']
    if not retake:
        del fields['mode'], fields['target_frames']
    if 'references' not in modes and not motion:
        if retake:
            fields['reference_images']['anyOf'][0]['maxItems'] = 1
            fields['reference_images']['description'] = 'Omni retake only. One base64 PNG subject or midpoint reference.'
        else:
            del fields['reference_images']
    if not omni.get('reference_audio_video'):
        if retake:
            fields['reference_videos']['description'] = 'Omni retake only. One complete base64 MP4 selection.'
            fields['reference_audios']['description'] = 'Omni retake only. Optional matching base64 WAV.'
        else:
            del fields['reference_videos'], fields['reference_audios']
    if not any('default_resolutions' in model for model in models.values()):
        del fields['aspect_ratio']
    if any('generate_audio' in model for model in models.values()):
        # A client may copy every advertised default into an Omni request.
        fields['generate_audio'].pop('default')
    else:
        del fields['generate_audio']
    return schema


def submission_payload(request, capabilities):
    model = request.model if request.model is not None else capabilities['default_model']
    spec = capabilities['models'].get(model)
    payload = request.model_dump(exclude={'request_id', 'model'}, exclude_none=True, exclude_unset=True)
    for field in REFERENCE_FIELDS:
        if payload.get(field) == []:
            del payload[field]
    if spec is None:
        return payload  # The registry reports missing or disabled models.

    def reject(field, message, code='invalid_request'):
        raise JobError(400, code, message, details={'field': field, 'model': model, 'submitted': False})

    if payload.get('keyframes') == []:
        del payload['keyframes']
    if 'keyframes' in payload and 'continuation' not in payload:
        reject('keyframes', 'Use keyframes only with Omni continuation.')
    if 'continuation' in payload:
        if model != OMNI_MODEL or not spec.get('continuation', {}).get('enabled'):
            reject('continuation', 'Motion requires an enabled Omni continuation workflow.', 'input_mode_unavailable')
        if 'generate_audio' in payload:
            reject('generate_audio', 'Motion is silent. Omit generate_audio.')
        return payload
    retake = 'mode' in payload or 'target_frames' in payload
    if retake and 'retake' not in spec['modes']:
        field = 'mode' if 'mode' in payload else 'target_frames'
        code = 'input_mode_unavailable' if model == OMNI_MODEL else 'invalid_request'
        reject(field, f'{field} requires retake support. Omit it for ordinary clips.', code)
    if model == DWD_MODEL:
        for field in REFERENCE_FIELDS:
            if field in payload:
                reject(field, f'DWD does not accept {field}. Supply first_frame, last_frame or both.')
    elif not retake and not spec.get('reference_audio_video') and 'references' in spec['modes']:
        for field in ('reference_videos', 'reference_audios'):
            if field in payload:
                reject(field, f'Ordinary Omni clips on this Bridge do not accept {field}. Use PNG guides or reference_images.')
    if 'generate_audio' in payload and 'generate_audio' not in spec:
        if not payload['generate_audio']:
            reject('generate_audio', 'This model cannot generate a silent MP4. Check video_capabilities for audio options.')
        if retake or spec['output_audio'] != 'generated':
            reject('generate_audio', 'This mode does not support explicitly requesting generated audio.')
        del payload['generate_audio']
    return payload


def tools_for(jobs, worker_ready, structured):
    models = jobs.video_models
    slots = CallSlots(jobs.home, 'video-upload')
    capabilities = models.capabilities()
    schema = submission_schema(capabilities)

    async def discover(_ctx, args):
        _Arguments.model_validate(args)
        return structured(models.capabilities())

    async def submit(_ctx, args):
        request = SubmitArguments.model_validate(args)
        payload = submission_payload(request, capabilities)
        workflow = models.workflow(request.model, payload)
        while worker_ready():
            with slots.claim() as acquired:
                if acquired:
                    job = await anyio.to_thread.run_sync(jobs.submit, request.request_id, workflow, payload)
                    return structured(job)
            await asyncio.sleep(.05)
        raise JobError(503, 'worker_unavailable', 'The Bridge worker is unavailable')

    async def status(_ctx, args):
        task = TaskArguments.model_validate(args)
        return structured(await asyncio.to_thread(jobs.status, task.task_id))

    async def result(_ctx, args):
        task = TaskArguments.model_validate(args)
        _, metadata = await asyncio.to_thread(jobs.result_info, task.task_id)
        return structured({'task_id': task.task_id, **metadata, 'mime_type': 'video/mp4',
                           'download_path': f'/api/v1/jobs/{task.task_id}/result'})

    async def finalize(_ctx, args):
        request = FinalizeArguments.model_validate(args)
        payload = {'continuation': {'action': 'finalize', 'chain_id': request.chain_id,
                                    'segment_ids': request.segment_ids}}
        if not worker_ready():
            raise JobError(503, 'worker_unavailable', 'The Bridge worker is unavailable')
        return structured(await asyncio.to_thread(jobs.submit, request.request_id,
                                                    models.workflow(OMNI_MODEL, payload), payload))

    task_schema = TaskArguments.model_json_schema()
    ordinary = next(iter(capabilities['models'].values()))
    description = ('Submit one video. '
                   f'Ordinary clips default to {ordinary["frames"]} frames at {ordinary["fps"]} fps. '
                   'Save the returned task_id for video_status and video_result. See video_capabilities for supported inputs.')
    if 'aspect_ratio' in schema['properties']:
        description += ' On measured image routes omit resolution for ~480p. Custom sizes up to 921600 pixels per frame are allowed. Sources are retained. Per-image pixel and 600 s runtime warnings are advisory.'
    if all(spec['output_audio'] == 'generated' for spec in capabilities['models'].values()):
        description += ' Ordinary clips default to generated 32 kHz stereo audio.'
    tools = {
        'video_capabilities': (discover, 'Read enabled video models, defaults, input modes, sizes, timing estimates and audio policies.',
                               _Arguments.model_json_schema()),
        'video_submit': (submit, description, schema),
        'video_status': (status, 'Read video progress. Follow status_detail.next_action and poll_after_seconds. '
                                 'When completed call video_result.', task_schema),
        'video_result': (result, 'Return MP4 metadata and download_path. GET it directly from the Bridge base URL.', task_schema),
    }

    if 'continuation' in schema['properties']:
        tools['video_finalize'] = (finalize, 'Join a reviewed Motion path without rendering. '
                                   'Success closes the chain. Use video_status and video_result.',
                                   FinalizeArguments.model_json_schema())
    return tools
