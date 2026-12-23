"""Check framework delivery and model projection using only a synthetic PNG."""
import base64
import hashlib
import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Annotated, Literal
import unittest
from unittest.mock import patch
from uuid import uuid4

from mcp import Client
from mcp.server import MCPServer
from mcp.types import CallToolResult, ImageContent
from PIL import Image
from pydantic import Field


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


class ClientExampleTests(unittest.TestCase):
    def test_reconnect_and_replay_store_one_attachment_and_one_record(self):
        identifier = str(uuid4())
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            command = [sys.executable, str(EXAMPLES / "mcp_client.py"), "--state-dir", temporary]
            for identity in ("--request-id", "--task-id"):
                result = subprocess.run(
                    [*command, identity, identifier, "--model", "chatr-omni-90k", "--preset", "quality"],
                    capture_output=True, text=True, check=True, timeout=10,
                )
                self.assertEqual(json.loads(result.stdout), {
                    "state": "completed", "attachment_id": identifier + ".png",
                })

            (attachment,) = directory.rglob("*.png")
            (record,) = directory.rglob("*.json")
            self.assertEqual(attachment.read_bytes(), (EXAMPLES / "robot.png").read_bytes())
            self.assertEqual(json.loads(record.read_text())["attachment_id"], attachment.name)


class AcceptanceEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_edit_replay_and_cleanup(self):
        with patch.object(sys, "path", [str(EXAMPLES), *sys.path]):
            verifier = importlib.import_module("verify_image_mcp")
        server = MCPServer("acceptance-fixture")
        png = (EXAMPLES / "robot.png").read_bytes()
        palette = (EXAMPLES / "palette.png").read_bytes()
        with Image.open(EXAMPLES / "robot.png") as image:
            width, height = image.size
        requests = {}
        sessions = []

        def conflict(code):
            return CallToolResult(content=[], structured_content={"error_code": code}, is_error=True)

        @server.tool()
        def image_submit(request_id: str, prompt: str, images: list[str] | None = None,
                         model: Literal["chatr-omni-90k", "qwen-image-2.1"] = "chatr-omni-90k",
                         preset: Literal["fast", "quality"] = "fast"):
            request = (prompt, preset, tuple(base64.b64decode(image) for image in (images or [])), model)
            if requests.setdefault(request_id, request) != request:
                return conflict("request_conflict")
            return CallToolResult(content=[], structured_content={"state": "pending", "task_id": request_id})

        @server.tool()
        def image_generate(request_id: str, prompt: str, images: list[str] | None = None,
                           model: Literal["chatr-omni-90k", "qwen-image-2.1"] = "chatr-omni-90k",
                           preset: Literal["fast", "quality"] = "fast",
                           wait_timeout_seconds: Annotated[int, Field(ge=1, le=180)] = 180):
            raise AssertionError("The acceptance client must use image_submit for generation")

        @server.tool()
        def image_status(task_id: str):
            if task_id not in requests:
                return conflict("task_not_found")
            return CallToolResult(content=[], structured_content={"state": "completed", "task_id": task_id})

        @server.tool()
        def image_result(task_id: str):
            return CallToolResult(
                content=[ImageContent(type="image", mime_type="image/png", data=base64.b64encode(png).decode())],
                structured_content={"task_id": task_id, "sha256": hashlib.sha256(png).hexdigest(),
                                    "width": width, "height": height},
            )

        def connection():
            sessions.append(None)
            return Client(server)

        with tempfile.TemporaryDirectory() as sandbox:
            with patch.object(verifier, "emit"), patch.object(tempfile, "tempdir", sandbox):
                args = SimpleNamespace(generate=False, edit=False, size=None, preset=None, model=None, wait_seconds=5)
                await verifier.run(connection, args)
                args.preset = "chatr"
                with self.assertRaisesRegex(RuntimeError, "does not advertise the requested preset"):
                    await verifier.run(connection, args)
                self.assertEqual(requests, {})
                args.preset = None
                args.generate = True
                args.model = "missing"
                with self.assertRaisesRegex(RuntimeError, "does not advertise"):
                    await verifier.run(connection, args)
                self.assertEqual(requests, {})
                args.model, args.edit, args.preset = "qwen-image-2.1", True, "fast"
                await verifier.run(connection, args)
            self.assertEqual(list(Path(sandbox).iterdir()), [])

        self.assertEqual(len(sessions), 10)
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(request[1] == "fast" for request in requests.values()))
        self.assertTrue(all(request[3] == "qwen-image-2.1" for request in requests.values()))
        self.assertEqual([request[2] for request in requests.values()], [(), (png, palette)])
