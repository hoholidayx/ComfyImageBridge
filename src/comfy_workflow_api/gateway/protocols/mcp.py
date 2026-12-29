"""Shared MCP image and speech tools, plus HTTP video tools."""
import asyncio
import base64
import json

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...backend import ExternalGpuBusy
from ...workflows import h3_image
from ...workflows.image_contract import MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, MAX_PROMPT_LENGTH, ImagePreset
from ...workflows.image_jobs import ACTIVE
from ...workflows.image_jobs.request import ImageJobError, MAX_IMAGE_BYTES, MAX_IMAGE_TOTAL_BYTES, SIZE_HINT
from ...workflows.qwen_uni.contract import CHATR, DEFAULT_MODEL, DEFAULT_PRESETS, MAX_REFERENCES, QWEN
from ...media_input import decode_pngs
from ...workflows.tts.store import TTSError
from ...version import VERSION
from ..native.jobs import JobError
from .mcp_slots import CallSlots
from .mcp_status import ImageStatus, SpeechStatus, VideoStatus


MCP_PATH = '/mcp'
MAX_HTTP_BODY = 48 * 1024**2
MAX_IMAGE_WAIT_SECONDS = 180
UUID_PATTERN = r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
_POLL_SECONDS = 0.5
SERVER_INSTRUCTIONS = (
    'Use image_generate for one PNG or image_submit for background work. '
    'On timeout, use image_status with the original request_id as task_id. '
    'When completed, call image_result. Reuse IDs only for identical retries.'
)


class _Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class _SubmitArguments(_Arguments):
    request_id: str = Field(pattern=UUID_PATTERN, description='Host-generated lowercase UUID. Also the image task_id.')
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_LENGTH)
    model: str = Field(default=DEFAULT_MODEL, description=f'{CHATR} for everyday use, {QWEN} for original Qwen UNI.')
    preset: ImagePreset = DEFAULT_PRESETS[DEFAULT_MODEL]
    size: str = Field(default='auto', max_length=16, description=SIZE_HINT)
    seed: str | None = Field(default=None, pattern=r'^[0-9]{1,20}$', examples=['42'],
                             description='Optional uint64 decimal string. Qwen edits select a fresh seed.')
    images: list[str] = Field(default_factory=list, max_length=h3_image.MAX_REFERENCES, description=(
        f'For edits, send ordered base64 PNGs. ChatR/Qwen: up to {MAX_REFERENCES}, named <image1>, <image2> in the prompt.'
    ))
    pose_control: bool = Field(default=False, examples=[True], description=(
        'Set true for depth-guided pose only. ChatR Omni v0.2 needs exactly two images: a depth map and a subject. '
        'Name their roles in the prompt. No auto-detection. Omit for ordinary edits.'
    ))


class _GenerateArguments(_SubmitArguments):
    wait_timeout_seconds: int = Field(
        default=MAX_IMAGE_WAIT_SECONDS, ge=1, le=MAX_IMAGE_WAIT_SECONDS,
        description='Seconds to wait after acceptance. On timeout, continue with image_status using the same task ID.',
    )


class _TaskArguments(_Arguments):
    task_id: str = Field(pattern=UUID_PATTERN)


def _structured(data, *, error=False):
    return types.CallToolResult(
        content=[types.TextContent(type='text', text=json.dumps(data, ensure_ascii=False))],
        structured_content=data, is_error=error,
    )


def _error(code, message, *, job=None, details=None):
    data = {'error_code': code, 'message': message}
    if details is not None:
        data['details'] = details
    if job is not None:
        data.update(task_id=job['task_id'], state=job['state'])
    return _structured(data, error=True)


def _validation_error(exc, schema):
    # Never send Pydantic's input (which can contain the entire media request) to the agent.
    issue = exc.errors(include_input=False, include_url=False, include_context=False)[0]
    location = issue['loc']
    field = '.'.join(map(str, location)) or 'arguments'
    properties = schema['properties']
    message = f"{field}: {issue['msg']}."
    details = {'field': field, 'reason': issue['type']}
    if issue['type'] == 'extra_forbidden':
        # Suggest the published spelling without silently renaming client arguments.
        match = next((key for key in properties if key.replace('_', '').lower() == field.lower()), None)
        if match:
            details['suggested_field'] = match
            message += f' Use {match}. ' + properties[match].get('description', '')
        elif properties:
            message += ' Allowed fields: ' + ', '.join(properties) + '.'
    elif location:
        spec = properties.get(location[0], {})
        if spec.get('description'):
            message += ' ' + spec['description']
        if spec.get('examples'):
            details['example'] = spec['examples'][0]
            message += ' Example: ' + json.dumps(details['example'])
    return _error('invalid_request', message, details=details)


def create_mcp_server(jobs, *, name, worker_ready, tts=None, tts_ready=None, native=None):
    home = getattr(jobs, 'home', None)
    upload_slots = CallSlots(home, 'upload')
    generate_slots = CallSlots(home, 'generate')

    def enqueue(request):
        try:
            images = decode_pngs(request.images, max_image_bytes=MAX_IMAGE_BYTES, max_total_bytes=MAX_IMAGE_TOTAL_BYTES,
                                 max_side=MAX_IMAGE_SIDE, max_pixels=MAX_IMAGE_PIXELS)
        except ValueError as exc:
            raise ImageJobError('invalid_request', str(exc), field='images') from exc
        return jobs.submit(request.request_id, request.prompt,
                           request.preset if 'preset' in request.model_fields_set else None,
                           request.size, request.seed, images,
                           model=request.model if 'model' in request.model_fields_set else None,
                           pose_control=request.pose_control)

    async def accept(request):
        while True:
            if not worker_ready():
                raise ImageJobError('worker_unavailable', 'Image job worker is unavailable')
            with upload_slots.claim() as acquired:
                if acquired:
                    # Retain the slot until decoding/admission finishes, even on client cancellation.
                    return await anyio.to_thread.run_sync(enqueue, request)
            await asyncio.sleep(.05)

    def fetch_png(task_id):
        metadata, png = jobs.result(task_id)
        return types.CallToolResult(
            structured_content=metadata,
            content=[types.ImageContent(type='image', mime_type='image/png', data=base64.b64encode(png).decode('ascii'))],
        )

    async def submit(_ctx, args):
        return _structured(await accept(_SubmitArguments.model_validate(args)))

    async def status(_ctx, args):
        request = _TaskArguments.model_validate(args)
        return _structured(await asyncio.to_thread(jobs.status, request.task_id))

    async def result(_ctx, args):
        request = _TaskArguments.model_validate(args)
        return await asyncio.to_thread(fetch_png, request.task_id)

    async def generate(ctx, args):
        request = _GenerateArguments.model_validate(args)
        with generate_slots.claim() as acquired:
            if not acquired:
                return _error('image_concurrency_limited', 'Too many synchronous image calls. Retry with the same request ID')
            job = await accept(request)
            task_id = job['task_id']
            try:
                async with asyncio.timeout(request.wait_timeout_seconds):
                    while job['state'] in ACTIVE:
                        if ctx.request is not None and await ctx.request.is_disconnected():
                            return _error('client_disconnected', 'Continue with the same image task ID', job=job)
                        await asyncio.sleep(_POLL_SECONDS)
                        job = await asyncio.to_thread(jobs.status, task_id)
                        if 'environment_error' in job:
                            raise ImageJobError(job['environment_error']['code'], ExternalGpuBusy.message)
                        if job['state'] in ACTIVE and not worker_ready():
                            raise ImageJobError('worker_unavailable', 'Image job worker is unavailable')
                if job['state'] == 'completed':
                    return await asyncio.to_thread(fetch_png, task_id)
                if job['state'] == 'expired':
                    raise ImageJobError('result_expired', 'Image result has expired')
                code = job.get('error_code') or 'generation_failed'
                raise ImageJobError(code, ExternalGpuBusy.message if code == ExternalGpuBusy.code else 'The image job failed')
            except TimeoutError:
                return _error('image_wait_timeout', 'Timed out waiting for the PNG. Continue with image_status', job=job)
            except ImageJobError as exc:
                return _error(exc.code, str(exc), job=job)

    models = jobs.models
    chatr_default = jobs.default_preset(CHATR)
    uni_default = jobs.default_preset(QWEN)
    instructions = SERVER_INSTRUCTIONS

    def model_schema(arguments):
        schema = arguments.model_json_schema()
        fields = schema['properties']
        # The queue resolves omitted presets per model.
        preset = fields['preset']
        preset.pop('default', None)
        preset['description'] = (
            f'fast for speed, quality for detail. Defaults: ChatR {chatr_default}, Qwen UNI {uni_default}.'
        )
        model = fields['model']
        model.update(enum=list(models), default=models[0])
        fields['images']['maxItems'] = jobs.max_images
        if h3_image.MODEL in models:
            limit = jobs.api.settings['h3_image']['max_images']
            model['description'] += f' {h3_image.MODEL} for quick 2K images or a different style.'
            preset['description'] += ' Omit for H3 Image.'
            fields['images']['description'] += f' H3 Image: up to {limit}, named <Picture 1>, <Picture 2>.'
            fields['pose_control']['description'] += ' H3 Image rejects true.'
        return schema

    tools = {
        'image_submit': (submit, 'Queue one image. Save task_id for image_status.', model_schema(_SubmitArguments)),
        'image_status': (status, 'Check progress and follow status_detail.next_action.',
                         _TaskArguments.model_json_schema()),
        'image_result': (result, 'Get the PNG after completion.', _TaskArguments.model_json_schema()),
        'image_generate': (generate, 'Create or edit one image and wait for the PNG.',
                           model_schema(_GenerateArguments)),
    }

    if tts is not None:
        from .mcp_tts import tools_for
        tools.update(tools_for(tts, tts_ready or worker_ready))
        instructions += ' For CPU speech, submit verbatim dialogue and separate acting instructions using tts_submit.'

    if native is not None and native.video_models is not None:
        from .mcp_video import tools_for as video_tools
        tools.update(video_tools(native, worker_ready, _structured))
        instructions += (' For video, use video_submit, video_status and video_result. '
                         'Check video_capabilities for enabled modes. Reuse request_id only for identical retries. '
                         'Save the separate task_id returned by video_submit for status and download.')

    async def list_tools(_, params):
        outputs = {'image_status': ImageStatus, 'tts_status': SpeechStatus, 'video_status': VideoStatus}
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=description, input_schema=schema,
                       output_schema=outputs[name].model_json_schema() if name in outputs else None)
            for name, (_, description, schema) in tools.items()
        ])

    def input_schema(name):
        return tools[name][2] if name in tools else None

    async def call_tool(ctx, params):
        if params.name not in tools:
            if params.name in ('tts_submit', 'tts_status', 'tts_result'):
                return _error('tts_disabled', 'Speech tools are disabled in this deployment')
            raise MCPError(code=types.INVALID_PARAMS, message='Unknown tool')
        handler = tools[params.name][0]
        try:
            return await handler(ctx, params.arguments or {})
        except ImageJobError as exc:
            return _error(exc.code, str(exc), details={'field': exc.field} if exc.field else None)
        except TTSError as exc:
            return _error(exc.code, str(exc))
        except JobError as exc:
            return _error(exc.code, str(exc), details=exc.details)
        except ValidationError as exc:
            return _validation_error(exc, input_schema(params.name))

    return Server(name, version=VERSION, instructions=instructions,
                  on_list_tools=list_tools, on_call_tool=call_tool, get_tool_input_schema=input_schema)


def create_mcp_app(jobs, *, name, worker_ready, hosts, origins, tts=None, tts_ready=None, native=None):
    server = create_mcp_server(jobs, name=name, worker_ready=worker_ready, tts=tts, tts_ready=tts_ready,
                               native=native)
    return server.streamable_http_app(
        streamable_http_path=MCP_PATH, json_response=True, stateless_http=True, max_request_body_size=MAX_HTTP_BODY,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins),
    )
