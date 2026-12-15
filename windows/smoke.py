"""Explicit live check via the public endpoints; no direct GPU submission or service management."""
import argparse
import asyncio
import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from mcp import Client
from mcp.types import ImageContent
from PIL import Image


async def image_test(args):
    task = str(uuid4())
    inputs = [base64.b64encode(path.read_bytes()).decode() for path in args.edit or []]
    async with Client(args.url + '/mcp') as client:
        listing = await client.list_tools()
        print('MCP: ' + ', '.join(t.name for t in listing.tools), flush=True)
        resp = await client.call_tool('image_submit', {'request_id': task, 'prompt':
              ('Make the geometric robot orange' if inputs else 'A red cube and blue circle on a plain white background'),
              'size': '512x512', 'seed':'37', 'images':inputs,
              **({'model':args.model} if args.model else {}), **({'preset':args.preset} if args.preset else {})})
        if resp.is_error:
            raise RuntimeError(resp.structured_content)
        print(json.dumps(resp.structured_content), flush=True)
    async with Client(args.url + '/mcp') as client, asyncio.timeout(240):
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
        block, = [b for b in r.content if isinstance(b, ImageContent)]
        data = base64.b64decode(block.data, validate=True)
        digest = sha256(data).hexdigest()
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if im.format != 'PNG' or im.size != (512,512) or digest != r.structured_content['sha256']:
                raise ValueError('PNG does not match the expectation or Bridge receipt')
        output = args.output_dir / (task + '.png')
        output.write_bytes(data)
        return {'task':task, 'format':'PNG','size':'512x512','bytes':len(data),'sha256':digest, 'path':str(output)}


def video_test(args):
    base = args.url + '/api/v1/jobs'
    headers = {'Authorization':'Bearer ' + args.token.read_text().strip()}
    body = {'workflow':'h3-omni-hybrid-v1','input':{'prompt':'The geometric robot slowly waves a hand.',
            'first_frame':base64.b64encode(args.video.read_bytes()).decode()}}
    req = Request(base, json.dumps(body).encode(), {**headers,'Content-Type':'application/json','Idempotency-Key':str(uuid4())})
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
        with urlopen(Request(base+'/'+task, headers=headers), timeout=20) as r:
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
    with urlopen(Request(base+'/'+task+'/result', headers=headers), timeout=60) as r:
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
    p.add_argument('--model',choices=('chatr-omni-90k','qwen-image-2.1'))
    p.add_argument('--preset',choices=('fast','quality'))
    modes.add_argument('--edit',type=Path,nargs='+')
    modes.add_argument('--video',type=Path)
    p.add_argument('--token',type=Path)
    args=p.parse_args()
    if args.video and not args.token:
        p.error('--video requires --token')
    args.output_dir.mkdir(parents=True, exist_ok=True)
    started=time.monotonic()
    result=video_test(args) if args.video else asyncio.run(image_test(args))
    print(json.dumps({**result,'seconds':round(time.monotonic()-started,1)}),flush=True)
