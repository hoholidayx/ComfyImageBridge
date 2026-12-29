"""Asynchronous task routes. Rendering stays in the shared worker."""
import asyncio
from contextlib import nullcontext
import json
import re

from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from ...storage import is_job_id
from ..native.jobs import JobError, request_key_pattern

max_body = 48 * 1024**2


class Download(FileResponse):
    async def __call__(self, scope, receive, send):
        with self.pin:
            await super().__call__(scope, receive, send)


def routes(jobs, worker_ready):
    submit_slots = asyncio.Semaphore(2)

    async def handle(request):
        try:
            if request.url.path == '/api/v1/video/capabilities':
                if jobs.video_models is None:
                    raise JobError(404, 'unknown_workflow', 'Video model discovery is unavailable')
                return JSONResponse(jobs.video_models.capabilities(), headers={'Cache-Control': 'no-store'})
            if request.url.path == '/api/v1/h3-omni/capabilities':
                from ...workflows.h3_omni.compiler import workflow_id
                runner = jobs.runners.get(workflow_id)
                profile = getattr(runner, 'resource_profile', None)
                if profile is None:
                    raise JobError(404, 'unknown_workflow', 'Measured H3 Omni capabilities are unavailable')
                return JSONResponse(profile.capabilities(), headers={'Cache-Control': 'no-store'})
            task_id = request.path_params.get('task_id')
            if task_id is not None and not is_job_id(task_id):
                raise JobError(404, 'task_not_found', 'Task was not found')
            if request.method == 'POST' and task_id is None:
                if not worker_ready():
                    raise JobError(503, 'worker_unavailable', 'The Bridge worker is unavailable')
                key = request.headers.get('idempotency-key', '')
                if not request_key_pattern.fullmatch(key):
                    raise JobError(400, 'invalid_request', 'A valid Idempotency-Key header is required')
                if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                    raise JobError(415, 'invalid_request', 'Expected application/json')
                async with submit_slots:
                    raw = bytearray()
                    async for chunk in request.stream():
                        if len(raw) + len(chunk) > max_body:
                            raise JobError(413, 'request_too_large', 'The request exceeds the Bridge body limit')
                        raw.extend(chunk)
                    try:
                        payload = json.loads(raw)
                    except (ValueError, RecursionError) as exc:
                        raise JobError(400, 'invalid_request', 'Expected valid JSON') from exc
                    if (not isinstance(payload, dict) or set(payload) != {'workflow', 'input'}
                            or not isinstance(payload['workflow'], str)):
                        raise JobError(400, 'invalid_request', 'Expected workflow and input')
                    data = await asyncio.to_thread(jobs.submit, key, payload['workflow'], payload['input'])
                return JSONResponse(data, status_code=202, headers={'Cache-Control': 'no-store'})
            if task_id is None:
                limit = request.query_params.get('limit', '20')
                cursor = request.query_params.get('cursor', str(2**63-1))
                key = request.query_params.get('request_key')
                if not (re.fullmatch(r'[0-9]{1,3}', limit) and 1 <= int(limit) <= 100
                        and re.fullmatch(r'[0-9]{1,19}', cursor) and 1 <= int(cursor) <= 2**63-1
                        and (key is None or request_key_pattern.fullmatch(key))):
                    raise JobError(400, 'invalid_request', 'Invalid task list filter')
                data = await asyncio.to_thread(jobs.list, int(limit), int(cursor), key)
            elif request.url.path.endswith('/result'):
                path, result = await asyncio.to_thread(jobs.result, task_id)
                response = Download(path, media_type='video/mp4', headers={
                    'Cache-Control': 'no-store', 'X-Content-SHA256': result['sha256'],
                })
                response.pin = (await asyncio.to_thread(jobs.download_pin, task_id)
                                if 'chain_id' in result else nullcontext())
                return response
            elif request.method == 'POST':
                data = await asyncio.to_thread(jobs.cancel, task_id)
            else:
                data = await asyncio.to_thread(jobs.status, task_id)
            return JSONResponse(data, headers={'Cache-Control': 'no-store'})
        except JobError as exc:
            headers = {'Cache-Control': 'no-store'}
            error = {'code': exc.code, 'message': str(exc)}
            if exc.details is not None:
                error['details'] = exc.details
            return JSONResponse({'error': error}, exc.status, headers=headers)

    return [
        Route('/api/v1/video/capabilities', handle, methods=['GET']),
        Route('/api/v1/h3-omni/capabilities', handle, methods=['GET']),
        Route('/api/v1/jobs', handle, methods=['POST', 'GET']),
        Route('/api/v1/jobs/{task_id}', handle, methods=['GET']),
        Route('/api/v1/jobs/{task_id}/cancel', handle, methods=['POST']),
        Route('/api/v1/jobs/{task_id}/result', handle, methods=['GET']),
    ]
