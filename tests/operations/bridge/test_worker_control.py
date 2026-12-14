"""Refuse stale and foreign worker identities even if the PID or lock path matches."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from comfy_workflow_api.operations.bridge import worker_control as module
from comfy_workflow_api.storage import write_json
from comfy_workflow_api.version import VERSION


class WorkerOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = self.root/'settings.toml'
        config.write_text('data_dir="data"\n')
        self.enterContext(patch.dict(os.environ, {'COMFY_BRIDGE_CONFIG': str(config)}))
        self.control = module.WorkerControl(self.root)
        self.owner = {'pid': 132, 'uid': os.getuid(), 'start_ticks': '15', 'boot_id': 'fixture',
                      'command': self.control.command}
        self.saved = {'process': self.owner, 'phase': 'running', 'version': VERSION,
                      'config_hash': self.control.config_hash}
        write_json(self.control.state_file, self.saved)
        self.lock = self.enterContext(patch.object(module, 'lock_owner', return_value=132))
        self.identity = self.enterContext(patch.object(module, 'identity', return_value=self.owner))
        self.enterContext(patch.object(module, 'detached', return_value=True))
        self.enterContext(patch.object(module, 'ignores_hangup', return_value=True))

    def test_free_lock_takes_precedence_over_stale_ready_record(self):
        self.assertTrue(self.control.ready())
        self.lock.return_value = None
        self.assertFalse(self.control.ready())
        self.assertEqual(self.control._stop()['state'], 'stopped')

    def test_reused_pid_foreign_lock_and_old_release_refuse_management(self):
        for process in (dict(self.owner, start_ticks='16'), dict(self.owner, boot_id='other'),
                        dict(self.owner, command=['other']), None):
            with self.subTest(process=process):
                self.identity.return_value = process
                self.assertEqual(self.control.status()['state'], 'lock_conflict')
                with self.assertRaises(RuntimeError):
                    self.control._start()
                with self.assertRaises(RuntimeError):
                    self.control._stop()
        self.identity.return_value = self.owner
        write_json(self.control.state_file, dict(self.saved, version='old'))
        self.assertEqual(self.control.status()['state'], 'version_conflict')
        with self.assertRaises(RuntimeError):
            self.control._stop()

    def test_changed_identity_after_pidfd_open_receives_no_signal(self):
        self.identity.side_effect = [self.owner, dict(self.owner, start_ticks='99')]
        with patch.object(os, 'pidfd_open', return_value=57, create=True), patch.object(os, 'close') as close, \
                patch.object(module.signal, 'pidfd_send_signal', create=True) as send:
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                self.control._stop()
        send.assert_not_called()
        close.assert_called_once_with(57)

    def test_changed_configuration_requires_explicit_worker_restart(self):
        write_json(self.control.state_file, dict(self.saved, config_hash='previous'))
        self.assertEqual(self.control.status()['state'], 'deployment_mismatch')
        with self.assertRaisesRegex(RuntimeError, 'deployment_mismatch'):
            self.control._start()

    def test_http_listener_and_images_route_settings_can_change_independently(self):
        self.control.config.write_text('data_dir="data"\n[mcp]\nport=23456\n[openai_images]\nenabled=true\n')
        self.assertTrue(module.WorkerControl(self.root).ready())
