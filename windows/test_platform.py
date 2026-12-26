"""Offline Windows-only acceptance: process locks, instance identity, shared imports."""
from pathlib import Path
from contextlib import closing
import os
import socket
import subprocess
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))


@unittest.skipUnless(os.name=='nt','Native Windows contract')
class WindowsChecks(unittest.TestCase):
    def test_cross_process_locks(self):
        from comfy_workflow_api.storage import try_file_lock
        script=("import sys;from pathlib import Path;from comfy_workflow_api.storage import try_file_lock;"
                "c=try_file_lock(Path(sys.argv[1]), shared=sys.argv[2]=='s');h=c.__enter__();"
                "print('acquired' if h else 'busy');c.__exit__(None,None,None)")
        env=dict(os.environ, PYTHONPATH=str(SRC))
        with tempfile.TemporaryDirectory() as d:
            lock=Path(d)/'probe'
            def attempt(kind):
                return subprocess.check_output([sys.executable,'-B','-c',script,str(lock),kind],env=env,text=True).strip()
            with try_file_lock(lock) as h:
                self.assertIsNotNone(h)
                self.assertEqual(attempt('x'),'busy')
                self.assertEqual(attempt('s'),'busy')
            with try_file_lock(lock,shared=True):
                self.assertEqual(attempt('x'),'busy')
                self.assertEqual(attempt('s'),'acquired')
            self.assertEqual(attempt('x'),'acquired')

    def test_listener_identity(self):
        from comfy_workflow_api.platforms.windows import listener_identity
        with closing(socket.socket()) as s:
            s.bind(('127.0.0.1',0));s.listen();port=s.getsockname()[1]
            ident=listener_identity(port)
            self.assertTrue(ident.startswith(f'windows:{os.getpid()}:'))
            self.assertEqual(ident,listener_identity(port))
        self.assertIsNone(listener_identity(port))

    def test_native_entrypoint_and_shared_gateway_do_not_import_ubuntu_management(self):
        import comfy_workflow_api.server
        import comfy_workflow_api.shared.queues
        self.assertNotIn('comfy_workflow_api.operations.runtime',sys.modules)
        self.assertNotIn('comfy_workflow_api.workflows.tts.executor',sys.modules)

if __name__=='__main__':
    unittest.main()
