"""Bound stdio frames before handing them to the MCP SDK's protocol parser."""
import logging
import os
import sys

import anyio
from mcp.server.stdio import stdio_server

from .mcp import MAX_HTTP_BODY


async def bounded_lines(stream, limit):
    while True:
        line = await anyio.to_thread.run_sync(stream.readline, limit + 1)
        if not line:
            return
        if len(line) - int(line.endswith(b'\n')) > limit:
            logging.getLogger(__name__).error('MCP stdio request exceeds %d bytes; closing session', limit)
            return
        try:
            text = line.decode('utf-8')
        except UnicodeDecodeError:
            logging.getLogger(__name__).error('Invalid UTF-8 in MCP stdio request; closing session')
            return
        yield text


async def run_stdio(server):
    # Supplying bounded input replaces the SDK's default stdin claim. Reserve the
    # wire for the reader and give any handler subprocess an ordinary closed input.
    fd = sys.stdin.fileno()
    with os.fdopen(os.dup(fd), 'rb') as wire, open(os.devnull, 'rb') as empty:
        os.dup2(empty.fileno(), fd)
        try:
            async with stdio_server(stdin=bounded_lines(wire, MAX_HTTP_BODY)) as (reader, writer):
                await server.run(reader, writer, server.create_initialization_options())
        finally:
            os.dup2(wire.fileno(), fd)
