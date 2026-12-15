"""Regression checks for code shared across generation and Ubuntu operations."""
from contextlib import nullcontext
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock
import uuid

from comfy_workflow_api import WorkflowAPI
from comfy_workflow_api.backend import GenerationRuntime
from comfy_workflow_api.workflows.image_jobs.service import ImageJobs
from support.fixtures import FakeComfyUI, ROBOT, ROOT


class GenerationBoundaryTests(unittest.TestCase):
    def test_generation_and_operations_can_be_loaded_independently(self):
        checks = [
            (('api', 'generation', 'workflows.image_jobs.service'),
             ('operations', 'gateway')),
            (('operations.comfyui.render_probe', 'operations.runtime', 'operations.maintenance.cleanup',
              'operations.power.cycle', 'operations.hardware.smtp_setup'),
             ('api', 'generation', 'gateway', 'workflows.image_jobs.service',
              'operations.hardware.monitor', 'operations.hardware.sender')),
            (('operations.comfyui.readiness',),
             ('operations.comfyui.manager', 'operations.comfyui.render_probe', 'operations.power.guard')),
            (('gateway.dispatch', 'gateway.native.jobs'), ('gateway.protocols', 'workflows.image_jobs.service')),
        ]
        if find_spec('PIL') is not None:
            checks.append((('workflows.h3_omni.runner', 'workflows.h3_omni.multiref'),
                           ('gateway', 'workflows.image_jobs')))
        for imports, forbidden in checks:
            with self.subTest(imports=imports):
                script = (
                    "import importlib, sys\n"
                    f"for name in {imports!r}: importlib.import_module('comfy_workflow_api.' + name)\n"
                    f"found = [n for n in {forbidden!r} if 'comfy_workflow_api.' + n in sys.modules]\n"
                    "assert not found, found"
                )
                run = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)

    def test_generation_uses_supplied_runtime_for_text_and_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('config', 'workflows'):
                shutil.copytree(ROOT/name, root/name)
            client = FakeComfyUI()
            runtime = Mock(spec=GenerationRuntime)
            runtime.submitting.return_value = nullcontext('test-instance')
            runtime.accepting.return_value = nullcontext()
            runtime.fetching.return_value = nullcontext()
            runtime.retired.return_value = None
            api = WorkflowAPI(root, client=client, runtime_factory=lambda backend: runtime)
            api.settings['poll_interval'] = 0
            api.settings['retention']['auto_cleanup'] = False
            jobs = ImageJobs(api)
            for images in ((), (ROBOT,)):
                job = str(uuid.uuid4())
                jobs.submit(job, 'A geometric robot', images=images)
                jobs.tick()
                client.complete()
                jobs.tick()
                self.assertEqual(jobs.result(job)[1], ROBOT)
            self.assertEqual(runtime.require_ready.call_count, 2)
            self.assertEqual(runtime.submitting.call_count, 2)
            self.assertEqual(runtime.fetching.call_count, 2)
            self.assertEqual(len(client.posts), 2)
            self.assertEqual(client.uploads, [ROBOT])
            self.assertFalse((api.data/'comfyui-service').exists())
            self.assertFalse((api.data/'sleep-guard').exists())
