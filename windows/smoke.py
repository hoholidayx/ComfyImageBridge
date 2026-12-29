"""Explicit live check via the public endpoints; no direct GPU submission or service management."""
import argparse
import asyncio
import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from mcp import Client
from mcp.types import ImageContent
from PIL import Image


async def image_test(args):
    task = str(uuid4())
    inputs = [base64.b64encode(path.read_bytes()).decode() for path in args.edit or []]
    h3 = args.model == 'minimax-h3-image'
    size = args.size or ('1024x1024' if h3 else '512x512')
    prompt = 'A red cube and blue circle on a plain white background'
    if inputs:
        prompt = 'Make the geometric robot orange'
        if h3:
            pictures = ', '.join(f'<Picture {i}>' for i in range(1, len(inputs) + 1))
            prompt = f'Arrange the shapes from {pictures} in order on a white background.'
    async with Client(args.url + '/mcp') as client:
        listing = await client.list_tools()
        print('MCP: ' + ', '.join(t.name for t in listing.tools), flush=True)
        submit = next(t for t in listing.tools if t.name == 'image_submit')
        models = submit.input_schema['properties']['model']
        model = args.model or models['default']
        if model not in models['enum']:
            raise ValueError(f'{model} is unavailable. Enabled models: {models["enum"]}')
        resp = await client.call_tool('image_submit', {'request_id': task, 'prompt':prompt,
              'size': size, 'seed':'37', 'images':inputs,
              **({'model':args.model} if args.model else {}), **({'preset':args.preset} if args.preset else {})})
        if resp.is_error:
            raise RuntimeError(resp.structured_content)
        print(json.dumps(resp.structured_content), flush=True)
    async with Client(args.url + '/mcp') as client, asyncio.timeout(1200 if h3 else 240):
        while True:
            r = await client.call_tool('image_status', {'task_id':task})
            if r.is_error or r.structured_content['state'] in ('failed','expired'):
                raise RuntimeError(r.structured_content)
            if r.structured_content['state'] == 'completed':
                break
            await asyncio.sleep(2)
        r = await client.call_tool('image_result', {'task_id':task})
        if r.is_error:
            raise RuntimeError(r.structured_content)
        metadata = r.structured_content
        if metadata['model'] != model:
            raise ValueError(f'Expected {model}, received {metadata["model"]}')
        if h3:
            expected = dict(preset='native', sampler_class='KSampler', sampler_name='euler', scheduler='simple',
                            steps=6, cfg=1, denoise=1, use_lora=False, seed='37')
            if metadata['seed_used'] != '37' or not expected.items() <= metadata['sampling_config'].items():
                raise ValueError(f'Unexpected H3 Image sampling: {metadata}')
        block, = [b for b in r.content if isinstance(b, ImageContent)]
        data = base64.b64decode(block.data, validate=True)
        digest = sha256(data).hexdigest()
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if (im.format != 'PNG' or f'{im.width}x{im.height}' != size or digest != metadata['sha256']
                    or im.size != (metadata['width'], metadata['height'])):
                raise ValueError('PNG does not match the expectation or Bridge receipt')
        output = args.output_dir / (task + '.png')
        output.write_bytes(data)
        return {'task':task, 'format':'PNG', 'size':size, 'bytes':len(data), 'path':str(output), **metadata}


def video_test(args):
    base = args.url + '/api/v1/jobs'
    body = {'workflow':'h3-omni-hybrid-v1','input':{'prompt':'The geometric robot slowly waves a hand.',
            'first_frame':base64.b64encode(args.video.read_bytes()).decode()}}
    req = Request(base, json.dumps(body).encode(), {'Content-Type':'application/json','Idempotency-Key':str(uuid4())})
    try:
        with urlopen(req, timeout=30) as r:
            job = json.load(r)
    except Exception as exc:
        if hasattr(exc, 'read'):
            print(exc.read(800))
        raise
    task = job['task_id']; print(task, job['state'], flush=True)
    deadline = time.monotonic() + 750; previous = None
    while time.monotonic() < deadline:
        with urlopen(base+'/'+task, timeout=20) as r:
            job = json.load(r)
        if previous != job['state']:
            print(job['state'], flush=True); previous = job['state']
        if job['state'] in ('completed','succeeded'):
            break
        if job['state'] in ('failed','cancelled','expired'):
            raise RuntimeError(job)
        time.sleep(2)
    else:
        raise TimeoutError(task + ': no resubmission')
    with urlopen(base+'/'+task+'/result', timeout=60) as r:
        content = r.read()
        digest = sha256(content).hexdigest()
        if content[4:8] != b'ftyp' or digest != r.headers['X-Content-SHA256']:
            raise ValueError('MP4 does not match the receipt')
    output = args.output_dir/(task+'.mp4');output.write_bytes(content)
    return {'task':task,'format':'MP4','bytes':len(content),'sha256':digest,'path':str(output)}


if __name__ == '__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--url',default='http://127.0.0.1:8787')
    p.add_argument('--output-dir',type=Path,required=True)
    modes=p.add_mutually_exclusive_group()
    p.add_argument('--model',help='Image model ID advertised by image_submit')
    p.add_argument('--size',help='Explicit WIDTHxHEIGHT. Defaults to 1024x1024 for H3 Image, 512x512 for UNI.')
    p.add_argument('--preset',choices=('fast','quality'))
    modes.add_argument('--edit',type=Path,nargs='+')
    modes.add_argument('--video',type=Path)
    args=p.parse_args()
    if args.size is not None and not re.fullmatch(r'[1-9][0-9]*x[1-9][0-9]*', args.size):
        p.error('--size requires WIDTHxHEIGHT')
    args.output_dir.mkdir(parents=True, exist_ok=True)
    started=time.monotonic()
    result=video_test(args) if args.video else asyncio.run(image_test(args))
    print(json.dumps({**result,'seconds':round(time.monotonic()-started,1)}),flush=True)
