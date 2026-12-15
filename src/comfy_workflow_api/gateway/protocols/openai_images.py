"""OpenAI Images HTTP routes backed by the shared durable image queue."""
import asyncio
import base64
import hashlib
import json
import re
import sqlite3
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ...backend import ExternalGpuBusy
from ...task_diagnostics import THERMAL_STOP
from ...workflows import h3_image
from ...workflows.qwen_uni.contract import CHATR, QWEN, MAX_PROMPT_LENGTH
from ...workflows.image_jobs import ACTIVE
from ...workflows.image_jobs.request import (
    ImageJobError, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, MAX_IMAGE_TOTAL_BYTES,
)
from ...media_input import MediaLimitError, normalize_reference


MODEL_ID = CHATR
MAX_EDIT_BODY = 48 * 1024**2
MAX_GENERATION_BODY = 128 * 1024
_IDEMPOTENCY_KEY = re.compile(r'[A-Za-z0-9._-]{1,128}')
_NAMESPACE = uuid5(NAMESPACE_URL, 'urn:comfy-image-bridge:openai-images')
_UPLOAD_SECONDS = 60
_POLL_SECONDS = 0.5
_FORM_VALUES = {'n': ('1', 1), 'stream': ('false', False), 'partial_images': ('0', 0)}
_JOB_ERROR_STATUS = {
    'model_not_found': 404, 'invalid_request': 400, 'task_not_found': 404, 'request_conflict': 409, 'result_expired': 410,
    'queue_full': 429, 'backend_unavailable': 503, 'h3_image_unavailable': 503, ExternalGpuBusy.code: 503,
    THERMAL_STOP: 503,
}


class _Parameters(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')

    prompt: str = Field(max_length=MAX_PROMPT_LENGTH, pattern=r'\S')
    model: str = MODEL_ID
    size: str = 'auto'
    quality: Literal['auto', 'low', 'medium', 'high'] = 'auto'
    n: int = Field(default=1, ge=1, le=1)
    output_format: Literal['png'] = 'png'
    response_format: Literal['b64_json'] = 'b64_json'
    stream: bool = False
    partial_images: int = Field(default=0, ge=0, le=0)


class _ImagesError(Exception):
    def __init__(self, status, code, message, param=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.param = param

    def response(self, task_id=None):
        error_type = 'invalid_request_error'
        if self.status >= 500:
            error_type = 'server_error'
        elif self.status == 429:
            error_type = 'rate_limit_error'
        param = self.param if isinstance(self.param, str) and self.param.isascii() else None
        return JSONResponse(
            {'error': {'message': str(self), 'type': error_type, 'param': param, 'code': self.code}},
            status_code=self.status, headers=_response_headers(task_id),
        )


def _response_headers(task_id=None):
    headers = {'Cache-Control': 'no-store'}
    if task_id is not None:
        headers['X-Request-Id'] = task_id
    return headers


def _parameters(fields):
    if not isinstance(fields, dict):
        raise _ImagesError(400, 'invalid_request', 'Expected an object with image request parameters')
    try:
        params = _Parameters.model_validate(fields)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        param = error['loc'][0]
        raise _ImagesError(400, 'invalid_request', error['msg'], param) from exc
    if params.stream:
        raise _ImagesError(400, 'invalid_request', 'Only stream=false is supported', 'stream')
    if params.model not in (MODEL_ID, QWEN, h3_image.MODEL):
        raise _ImagesError(404, 'model_not_found', 'Unknown image model', 'model')
    return params


async def _bounded_body(request, limit):
    length = request.headers.get('content-length')
    if length is not None:
        try:
            declared_size = int(length)
        except ValueError as exc:
            raise _ImagesError(400, 'invalid_request', 'Invalid Content-Length') from exc
        if declared_size > limit:
            raise _ImagesError(413, 'request_too_large', 'Request body exceeds the byte limit')
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _ImagesError(413, 'request_too_large', 'Request body exceeds the byte limit')
        yield chunk


class _EditParser(MultiPartParser):
    def __init__(self, request):
        self.ended = False
        super().__init__(request.headers, self._body(request), max_files=h3_image.MAX_REFERENCES,
                         max_fields=len(_Parameters.model_fields), max_part_size=32 * 1024)

    def on_end(self):
        self.ended = True

    async def _body(self, request):
        async for chunk in _bounded_body(request, MAX_EDIT_BODY):
            yield chunk
        # python-multipart's finalize() does not check for a closing boundary.
        # Raise within Starlette's parse loop so it closes any unfinished file.
        if not self.ended:
            raise MultiPartException('Missing closing multipart boundary')


async def _edit_input(request):
    try:
        form = await _EditParser(request).parse()
    except MultiPartException as exc:
        raise _ImagesError(400, 'invalid_request', exc.message) from exc
    try:
        fields, uploads = {}, []
        for name, value in form.multi_items():
            if name in ('image', 'image[]') and isinstance(value, UploadFile):
                uploads.append(value)
                continue
            if name in fields or isinstance(value, UploadFile):
                raise _ImagesError(400, 'invalid_request', 'Unexpected or repeated multipart field', name)
            fields[name] = value
        for name, (wire_value, parsed_value) in _FORM_VALUES.items():
            if fields.get(name) == wire_value:
                fields[name] = parsed_value
        params = _parameters(fields)
        if not uploads:
            raise _ImagesError(400, 'invalid_request', 'Upload at least one reference image', 'image')
        images = []
        remaining = MAX_IMAGE_TOTAL_BYTES
        for upload in uploads:
            limit = min(MAX_IMAGE_BYTES, remaining)
            if upload.size > limit:
                raise _ImagesError(413, 'request_too_large', 'References exceed the upload byte limits', 'image')
            data = await upload.read()
            remaining -= len(data)
            images.append(data)
        return params, images
    finally:
        await form.close()


def _normalize_images(images):
    remaining = MAX_IMAGE_TOTAL_BYTES
    references = []
    for image in images:
        try:
            png = normalize_reference(image, max_bytes=min(MAX_IMAGE_BYTES, remaining),
                                      max_side=MAX_IMAGE_SIDE, max_pixels=MAX_IMAGE_PIXELS)
        except MediaLimitError as exc:
            raise _ImagesError(413, 'request_too_large', str(exc), 'image') from exc
        except ValueError as exc:
            raise _ImagesError(400, 'invalid_request', str(exc), 'image') from exc
        remaining -= len(png)
        references.append(png)
    return references


async def _generation_input(request):
    body = b''.join([chunk async for chunk in _bounded_body(request, MAX_GENERATION_BODY)])
    try:
        fields = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise _ImagesError(400, 'invalid_request', 'Expected valid JSON') from exc
    return _parameters(fields), []


def _admit(jobs, task_id, key, params, images):
    context = None
    if key is not None:
        context = {'quality': params.quality, 'size': params.size,
                   'source_sha256': [hashlib.sha256(image).hexdigest() for image in images]}
    preset = {'auto': None, 'low': 'fast', 'medium': 'quality', 'high': 'quality'}[params.quality]
    return jobs.submit(task_id, params.prompt, preset, params.size, images=_normalize_images(images),
                       model=params.model if 'model' in params.model_fields_set else None, idempotency_context=context)


def _completed_response(jobs, task_id):
    metadata, png = jobs.result(task_id, include_created=True)
    image = {'b64_json': base64.b64encode(png).decode('ascii')}
    return JSONResponse({'created': metadata['created'], 'data': [image]}, headers=_response_headers(task_id))


class _SubmitImages:
    """Hold a shared POST slot through the final ASGI response send."""

    def __init__(self, jobs, worker_ready, wait_timeout, slots, *, edit):
        self.jobs = jobs
        self.worker_ready = worker_ready
        self.wait_timeout = wait_timeout
        self.slots = slots
        self.read_input = _edit_input if edit else _generation_input
        self.media_type = 'multipart/form-data' if edit else 'application/json'

    async def __call__(self, scope, receive, send):
        if self.slots.locked():
            response = _ImagesError(429, 'image_concurrency_limited', 'Too many in-flight Images requests').response()
            return await response(scope, receive, send)
        async with self.slots:
            try:
                response = await self._submit(Request(scope, receive=receive))
            except ClientDisconnect:
                return
            await response(scope, receive, send)

    async def _submit(self, request):
        admitted_id = None
        try:
            content_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
            if content_type != self.media_type:
                raise _ImagesError(415, 'unsupported_media_type', f'Expected {self.media_type}')
            keys = request.headers.getlist('idempotency-key')
            key = keys[0] if keys else None
            if keys and (len(keys) != 1 or not _IDEMPOTENCY_KEY.fullmatch(key)):
                raise _ImagesError(400, 'invalid_request', 'Invalid Idempotency-Key', 'Idempotency-Key')
            if not self.worker_ready():
                raise _ImagesError(503, 'worker_unavailable', 'Image job worker is unavailable')
            try:
                async with asyncio.timeout(_UPLOAD_SECONDS):
                    params, images = await self.read_input(request)
            except TimeoutError:
                response = _ImagesError(408, 'image_upload_timeout', 'Timed out reading image request body').response()
                response.headers['Connection'] = 'close'
                return response
            task_id = str(uuid5(_NAMESPACE, key) if key is not None else uuid4())
            job = await asyncio.to_thread(_admit, self.jobs, task_id, key, params, images)
            admitted_id = job['task_id']
            return await self._wait_for_result(request, job)
        except ImageJobError as exc:
            return _ImagesError(_JOB_ERROR_STATUS.get(exc.code, 502), exc.code, str(exc)).response(admitted_id)
        except _ImagesError as exc:
            return exc.response(admitted_id)
        except (OSError, sqlite3.Error):
            return _ImagesError(503, 'storage_unavailable', 'Image job storage is unavailable').response(admitted_id)

    async def _wait_for_result(self, request, job):
        task_id = job['task_id']
        try:
            async with asyncio.timeout(self.wait_timeout):
                while job['state'] in ACTIVE:
                    try:
                        async with asyncio.timeout(_POLL_SECONDS):
                            while (await request.receive())['type'] != 'http.disconnect':
                                pass
                    except TimeoutError:
                        pass
                    else:
                        raise ClientDisconnect
                    job = await asyncio.to_thread(self.jobs.status, task_id)
                    if 'environment_error' in job:
                        raise ImageJobError(job['environment_error']['code'], ExternalGpuBusy.message)
                    if job['state'] in ACTIVE and not self.worker_ready():
                        raise _ImagesError(503, 'worker_unavailable', 'Image job worker is unavailable')
        except TimeoutError as exc:
            raise _ImagesError(504, 'image_wait_timeout', 'Timed out waiting for the image job') from exc
        if job['state'] == 'completed':
            return await asyncio.to_thread(_completed_response, self.jobs, task_id)
        if job['state'] == 'expired':
            raise ImageJobError('result_expired', 'Image result has expired')
        code = job.get('error_code') or 'generation_failed'
        raise ImageJobError(code, ExternalGpuBusy.message if code == ExternalGpuBusy.code else 'The image job failed')


def routes(jobs, worker_ready, *, wait_timeout):
    async def models(_request):
        return JSONResponse({'object': 'list', 'data': [
            {'id': model, 'object': 'model', 'created': 0, 'owned_by': 'comfy-image-bridge'}
            for model in jobs.models
        ]})

    slots = asyncio.BoundedSemaphore(2)
    return [
        Route('/v1/models', models, methods=['GET']),
        Route('/v1/images/generations', _SubmitImages(jobs, worker_ready, wait_timeout, slots, edit=False),
              methods=['POST']),
        Route('/v1/images/edits', _SubmitImages(jobs, worker_ready, wait_timeout, slots, edit=True),
              methods=['POST']),
    ]
