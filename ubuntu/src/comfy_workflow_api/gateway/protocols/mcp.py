"""The optional Streamable HTTP adapter for persistent single-image jobs."""
import asyncio
import base64
import json
from typing import Literal

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...contract import DEFAULT_PRESET, MAX_PROMPT_LENGTH
from ...workflows.qwen_uni.jobs.request import (
    ImageJobError, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, MAX_IMAGE_TOTAL_BYTES, MAX_IMAGES,
)
from ...media_input import decode_pngs
from ...version import VERSION


MCP_PATH = '/mcp'
MAX_HTTP_BODY = 48 * 1024**2
UUID_PATTERN = r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
SERVER_INSTRUCTIONS = (
    'Use image_submit, image_status and image_result for Qwen UNI image generation and editing. '
    'Keep the host-generated request_id for submission retries and use the returned task_id '
    'to check status and fetch the completed PNG. On deployments with H3 Omni enabled, submit video tasks '
    'through the Bearer-authenticated native HTTP endpoint /api/v1/jobs.'
)


class _Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class _SubmitArguments(_Arguments):
    request_id: str = Field(pattern=UUID_PATTERN, description='Stable UUID assigned by the host.')
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_LENGTH)
    preset: Literal['fast', 'quality'] = DEFAULT_PRESET
    size: str = Field(default='auto', max_length=16, description='auto, WxH or a supported aspect ratio.')
    seed: str | None = Field(default=None, pattern=r'^[0-9]{1,20}$', description='Optional uint64 decimal text. Fixed for text-to-image; edit always selects a fresh random seed.')
    images: list[str] = Field(default_factory=list, max_length=MAX_IMAGES, description='Ordered base64 PNGs supplied by the host.')


class _TaskArguments(_Arguments):
    task_id: str = Field(pattern=UUID_PATTERN)


def _structured(data, *, error=False):
    return types.CallToolResult(
        content=[types.TextContent(type='text', text=json.dumps(data, ensure_ascii=False))],
        structured_content=data, is_error=error,
    )


def _error(code, message):
    return _structured({'error_code': code, 'message': message}, error=True)


def create_mcp_app(jobs, *, name, worker_ready, hosts, origins):
    """Expose image tools over Streamable HTTP using the supplied queue."""
    upload_slots = asyncio.Semaphore(2)

    def submit(args):
        request = _SubmitArguments.model_validate(args)
        try:
            images = decode_pngs(request.images, max_image_bytes=MAX_IMAGE_BYTES, max_total_bytes=MAX_IMAGE_TOTAL_BYTES,
                                 max_side=MAX_IMAGE_SIDE, max_pixels=MAX_IMAGE_PIXELS)
        except ValueError as exc:
            raise ImageJobError('invalid_request', str(exc)) from exc
        return _structured(jobs.submit(request.request_id, request.prompt,
                                       request.preset if 'preset' in request.model_fields_set else None,
                                       request.size, request.seed, images))

    def status(args):
        request = _TaskArguments.model_validate(args)
        return _structured(jobs.status(request.task_id))

    def result(args):
        request = _TaskArguments.model_validate(args)
        metadata, png = jobs.result(request.task_id)
        return types.CallToolResult(
            structured_content=metadata,
            content=[types.ImageContent(type='image', mime_type='image/png', data=base64.b64encode(png).decode('ascii'))],
        )

    tools = {
        'image_submit': (submit, 'Submit one Qwen UNI image. Use ordered reference PNGs to edit.',
                         _SubmitArguments.model_json_schema()),
        'image_status': (status, 'Read the status of a submitted image task.', _TaskArguments.model_json_schema()),
        'image_result': (result, 'Retrieve the verified PNG for a completed image task.',
                         _TaskArguments.model_json_schema()),
    }

    async def list_tools(_, params):
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=description, input_schema=schema)
            for name, (_, description, schema) in tools.items()
        ])

    def input_schema(name):
        return tools[name][2] if name in tools else None

    async def call_tool(_, params):
        if params.name not in tools:
            raise MCPError(code=types.INVALID_PARAMS, message='Unknown image tool')
        handler = tools[params.name][0]
        try:
            if handler is submit:
                if not worker_ready():
                    return _error('worker_unavailable', 'Image job worker is unavailable')
                async with upload_slots:
                    return await asyncio.to_thread(handler, params.arguments or {})
            return await asyncio.to_thread(handler, params.arguments or {})
        except ImageJobError as exc:
            return _error(exc.code, str(exc))
        except ValidationError:
            return _error('invalid_request', 'Arguments do not match the image tool schema')

    server = Server(name, version=VERSION, instructions=SERVER_INSTRUCTIONS,
                    on_list_tools=list_tools, on_call_tool=call_tool,
                    get_tool_input_schema=input_schema)
    return server.streamable_http_app(
        streamable_http_path=MCP_PATH, json_response=True, stateless_http=True, max_request_body_size=MAX_HTTP_BODY,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins),
    )
