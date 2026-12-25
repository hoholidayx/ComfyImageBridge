"""MCP access to existing native video jobs and authenticated MP4 downloads."""
import asyncio
from typing import Literal

import anyio
from pydantic import BaseModel, ConfigDict, Field

from ...workflows.video import OMNI_MODEL
from ..native.auth import authorize, request_key_pattern
from ..native.jobs import JobError
from .mcp_slots import CallSlots


class SubmitArguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    request_id: str = Field(pattern=f'^{request_key_pattern.pattern}$',
                            description='Stable native idempotency key. Keep it when retrying the same model and inputs.')
    model: str | None = Field(default=None, description='Video model alias from this Bridge’s enabled models.')
    prompt: str = Field(min_length=1, max_length=8000)
    first_frame: str | None = Field(default=None, description='Base64 PNG first-frame guide. DWD needs at least one frame guide.')
    last_frame: str | None = Field(default=None, description='Base64 PNG last-frame guide. DWD accepts it alone or with first_frame.')
    generate_audio: bool = Field(default=True, description=(
        'DWD only. Omit or use true for a generated 32 kHz stereo soundtrack. Use false for an MP4 without an audio stream.'
    ))
    reference_images: list[str] | None = Field(default=None, max_length=9,
                                               description='Ordered base64 PNG references. Only for enabled Omni workflows.')
    reference_videos: list[str] | None = Field(default=None, max_length=1,
                                               description='One base64 MP4 where Omni AV references are enabled.')
    reference_audios: list[str] | None = Field(default=None, max_length=1,
                                               description='One base64 WAV where Omni AV references are enabled.')
    resolution: str | None = Field(default=None, max_length=24, description=(
        'Explicit output width x height, e.g. 576x1024. Measured deployments check custom sizes against the selected model’s resource limits.'
    ))
    aspect_ratio: str | None = Field(default=None, max_length=9,
                                   description='Target ratio for the approximately 480p trial where supported, e.g. 9:16.')
    mode: Literal['recreate', 'transfer'] | None = Field(default=None, description='Only for enabled Omni retake.')
    target_frames: int | None = Field(default=None, ge=96, le=360, description='Only for enabled Omni retake.')


class TaskArguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    task_id: str = Field(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')


def tools_for(jobs, clients, worker_ready, structured):
    models = jobs.video_models
    slots = CallSlots(jobs.home, 'video-upload')
    schema = SubmitArguments.model_json_schema()
    schema['properties']['model'] = {'type': 'string', 'enum': list(models.adapters),
                                     'description': 'Select DWD explicitly for 2-step frame-guided video.'}
    if models.default is None:
        schema['required'].append('model')
    else:
        schema['properties']['model']['default'] = models.default

    def owner(ctx):
        header = ctx.request.headers.get('authorization', '') if ctx.request is not None else ''
        return authorize(header, clients)

    async def submit(ctx, args):
        client = owner(ctx)
        request = SubmitArguments.model_validate(args)
        payload = request.model_dump(exclude={'request_id', 'model'}, exclude_none=True, exclude_unset=True)
        if (request.model or models.default) == OMNI_MODEL:
            for field in ('reference_images', 'reference_videos', 'reference_audios'):
                if payload.get(field) == []:
                    del payload[field]
        workflow = models.workflow(request.model, payload)
        while worker_ready():
            with slots.claim() as acquired:
                if acquired:
                    job = await anyio.to_thread.run_sync(jobs.submit, client, request.request_id, workflow, payload)
                    return structured(job)
            await asyncio.sleep(.05)
        raise JobError(503, 'worker_unavailable', 'The Bridge worker is unavailable')

    async def status(ctx, args):
        client = owner(ctx)
        task = TaskArguments.model_validate(args)
        return structured(await asyncio.to_thread(jobs.status, client, task.task_id))

    async def result(ctx, args):
        client = owner(ctx)
        task = TaskArguments.model_validate(args)
        _, metadata = await asyncio.to_thread(jobs.result, client, task.task_id)
        return structured({'task_id': task.task_id, **metadata, 'mime_type': 'video/mp4',
                           'download_path': f'/api/v1/jobs/{task.task_id}/result'})

    task_schema = TaskArguments.model_json_schema()
    return {
        'video_submit': (submit, 'Submit a native video job using this HTTP connection’s Bearer credential. '
                                 'See GET /api/v1/video/capabilities for active input modes and sizes.', schema),
        'video_status': (status, 'Query an owned native video job using the same Bearer credential.', task_schema),
        'video_result': (result, 'Return verified MP4 metadata and an authenticated download path. '
                                 'Send the same Bearer credential when downloading.', task_schema),
    }
