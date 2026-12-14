from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from comfy_workflow_api.operations.hardware import task_resources
from comfy_workflow_api.storage import read_json


class TaskResourceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.pci = self.root / 'gpu'
        self.scope = self.root / 'task'
        self.pci.mkdir()
        self.scope.mkdir()
        self.resources = task_resources.TaskResources(self.pci)

    def observe(self, used, total, memory, *, before_submit=False):
        for key, value in (('used', used), ('total', total)):
            path = self.pci / ('mem_info_vram_' + key)
            if value is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(str(value))
        with patch.object(task_resources, 'memory', return_value={'available_bytes': memory}):
            self.resources.sample(before_submit=before_submit)

    def test_baseline_peak_and_ram_low_water_mark_are_saved_in_a_private_file(self):
        self.observe(0, 100, 80, before_submit=True)
        self.observe(80, 100, 76)
        self.observe(20, 100, 90)
        self.resources.save(self.scope)
        result = self.scope / 'resources.json'
        self.assertEqual(read_json(result), {
            'vram_before_bytes': 0,
            'vram_peak_bytes': 80,
            'vram_total_bytes': 100,
            'mem_available_min_bytes': 76,
            'vram_sample_count': 3,
        })
        self.assertEqual(stat.S_IMODE(result.stat().st_mode), 0o600)
        self.assertEqual(list(self.scope.iterdir()), [result])

    def test_missing_or_invalid_readings_do_not_turn_into_measurements(self):
        self.observe(None, None, None, before_submit=True)
        self.observe(10, 'N/A', True)
        self.observe(7, 0, -1)
        self.assertEqual(self.resources.summary, {
            'vram_before_bytes': None,
            'vram_peak_bytes': None,
            'vram_total_bytes': None,
            'mem_available_min_bytes': None,
            'vram_sample_count': 0,
        })
        self.observe('N/A', 100, 99)
        self.observe(101, 100, 95)
        self.observe(-1, 100, 91)
        self.observe(40, 100, 93)
        self.observe(90, 120, 92)
        self.assertEqual(self.resources.summary, {
            'vram_before_bytes': None,
            'vram_peak_bytes': 40,
            'vram_total_bytes': 100,
            'mem_available_min_bytes': 91,
            'vram_sample_count': 1,
        })
