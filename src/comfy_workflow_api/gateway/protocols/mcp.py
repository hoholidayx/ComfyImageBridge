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
from ...workflows.image_contract import FAST, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, MAX_PROMPT_LENGTH, QUALITY, ImagePreset
from ...workflows.image_jobs import ACTIVE
from ...workflows.image_jobs.request import ImageJobError, MAX_IMAGE_BYTES, MAX_IMAGE_TOTAL_BYTES, SIZE_HINT
from ...workflows.qwen_uni.contract import CHATR, DEFAULT_MODEL, DEFAULT_PRESETS, MAX_REFERENCES, QWEN, SAMPLING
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
POSE_CONTROL_INSTRUCTION = (
    'Set pose_control to true to explicitly request PoseStudio. '
    'Bridge does not detect depth maps or infer pose intent from the number of references.'
)
SERVER_INSTRUCTIONS = (
    'Use image_generate to create or edit one image. Select ChatR Omni or original Qwen UNI with model. '
    'Use image_submit, image_status and image_result for background work or to resume after a wait timeout. '
    f'{POSE_CONTROL_INSTRUCTION} '
    'For images the host-generated request_id is also the task_id. Retry with the same ID and inputs. '
    'Status tools include status_detail with measured phase progress, separate phase and result-ready ETA ranges, '
    'observation freshness and a recommended next action. Use relevant facts when a user asks for progress.'
)


class _Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


def _describe_preset(model, preset, default):
    default_label = ' (default)' if preset == default else ''
    return f'{preset}{default_label} {SAMPLING[model][preset]["steps"]}'


class _SubmitArguments(_Arguments):
    request_id: str = Field(pattern=UUID_PATTERN, description='Host-generated lowercase UUID. Also the image task_id.')
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_LENGTH)
    model: str = Field(default=DEFAULT_MODEL, description=f'Choose {CHATR} for ChatR Omni or {QWEN} for original UNI.')
    preset: ImagePreset = DEFAULT_PRESETS[DEFAULT_MODEL]
    size: str = Field(default='auto', max_length=16, description=SIZE_HINT)
    seed: str | None = Field(default=None, pattern=r'^[0-9]{1,20}$', examples=['42'],
                             description='Optional uint64 decimal string. Qwen edits select a fresh seed.')
    images: list[str] = Field(default_factory=list, max_length=h3_image.MAX_REFERENCES, description=(
        'Ordered base64 PNGs supplied by the host. Ordinary edits can use any reference count allowed by the model. '
        'When explicitly requesting depth-guided PoseStudio, supply a known pose depth map and a character reference. '
        'Identify their roles in the prompt using <image1> and <image2>.'
    ))
    pose_control: bool = Field(default=False, examples=[True], description=(
        f'{POSE_CONTROL_INSTRUCTION} PoseStudio V3 runs only for ChatR Omni v0.2 edits with exactly two references '
        'in fast or quality. Other ChatR and Qwen requests ignore the flag. '
        'Omit or use false for regular edits. Keep the original value when retrying the same request ID. '
        'Check pose_control_applied on completion.'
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
    submit_description = (
        f'Submit one image. Default model is {models[0]}. Use up to {MAX_REFERENCES} ordered PNGs for Qwen edits. '
        f'{POSE_CONTROL_INSTRUCTION}'
        ' PoseStudio V3 is available on ChatR Omni v0.2 with exactly two references in either preset.'
    )
    instructions = SERVER_INSTRUCTIONS
    result_description = 'Retrieve the verified PNG for a completed image task.'
    if h3_image.MODEL in models:
        h3 = jobs.api.settings['h3_image']
        limit = h3['max_images']
        h3_pose = f' {h3_image.MODEL} rejects pose_control=true.'
        submit_description += (f' MiniMax H3 Image accepts up to {limit} ordered references subject to its pixel budget. '
                               'Use <Picture 1> for the first PNG. Both presets run 6 steps.' + h3_pose)
        instructions += f' Select {h3_image.MODEL} explicitly for MiniMax H3 still images.' + h3_pose
        result_description += ' H3 Image reports model, seed_used and the executed sampling_config.'

    def model_schema(arguments):
        schema = arguments.model_json_schema()
        # A single schema covers models with different defaults. Let the queue resolve omission.
        preset = schema['properties']['preset']
        preset.pop('default', None)
        preset['description'] = (
            f'ChatR {_describe_preset(CHATR, FAST, chatr_default)} steps, {_describe_preset(CHATR, QUALITY, chatr_default)}. '
            f'Original UNI {_describe_preset(QWEN, FAST, uni_default)}, {_describe_preset(QWEN, QUALITY, uni_default)}. '
            'Retry with the same model and preset.'
        )
        model = schema['properties']['model']
        model.update(enum=list(models), default=models[0])
        if h3_image.MODEL in models:
            model['description'] += f' Choose {h3_image.MODEL} for MiniMax H3 still images.'
            preset['description'] += (' Omit for H3 Image. Both values run native Euler/simple, 6 steps, CFG 1, '
                                      'denoise 1, no LoRA. The result reports sampling_config.')
            schema['properties']['images']['description'] += (
                f' H3 Image accepts 0–{limit} PNGs. Use <Picture N> in upload order, starting at 1. '
                f'Each vision or VAE encoding may use up to {h3["max_reference_pixels"]} pixels. '
                f'All encodings plus output must fit {h3["max_total_pixels"]} pixels.')
            schema['properties']['pose_control']['description'] += h3_pose
            schema['properties']['seed']['description'] += ' H3 uses the supplied seed or selects one per task.'
        schema['properties']['images']['maxItems'] = jobs.max_images
        return schema

    tools = {
        'image_submit': (submit, submit_description, model_schema(_SubmitArguments)),
        'image_status': (status, 'Read image phase, scoped queue/step counts, elapsed time, ETA ranges and next action.',
                         _TaskArguments.model_json_schema()),
        'image_result': (result, result_description,
                         _TaskArguments.model_json_schema()),
        'image_generate': (generate, submit_description + ' Wait for the verified PNG or resume with the same task ID.',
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
