"""Exercise the actual CPU subprocess path with a synthetic executable and no model or network."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from uuid import uuid4

from comfy_workflow_api.workflows.tts.config import Config
from comfy_workflow_api.workflows.tts.executor import BreezeCPU, RenderError


FAKE = '''
import json, os, signal, stat, subprocess, sys, time, wave
from pathlib import Path

args = sys.argv[1:]
def option(key):
    return args[args.index(key) + 1]
model = Path(option('--model'))
fixture = model.parent
mode = model.read_text()
manifest = Path(option('--request-sequence'))
item, = json.loads(manifest.read_text())['requests']
# Write only a synthetic fixture outside private scratch, for contract inspection.
(fixture/'observed.json').write_text(json.dumps({
    'argv': args, 'item': item, 'input_perms': stat.S_IMODE(manifest.stat().st_mode),
    'scratch_perms': stat.S_IMODE(manifest.parent.stat().st_mode),
    'library_path': os.getenv('LD_LIBRARY_PATH'), 'threads': os.getenv('OMP_NUM_THREADS'),
    'test_secret': os.getenv('TEST_TTS_SENTINEL'),
}))
out = Path(option('--out-dir')) / (item['id'] + '.wav')
if mode == 'nonzero':
    print(item['text'], file=sys.stderr)
    sys.exit(9)
if mode == 'symlink':
    out.symlink_to(model)
elif mode == 'fifo':
    os.mkfifo(out)
elif mode == 'garbage':
    out.write_bytes(b'not audio')
elif mode == 'large':
    with out.open('wb') as stream:
        stream.write(b'x' * 1024 * 1024)
elif mode == 'oversize-temp':
    with (Path(os.environ['TMPDIR'])/'bad-model-asset').open('wb') as stream:
        stream.seek(64 * 1024 * 1024)
        stream.write(b'x')
elif mode == 'stall':
    # Both the CLI and a child ignore TERM. Killing only the main PID is not enough.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    script = ('import pathlib,signal,sys,time,os;signal.signal(signal.SIGTERM,signal.SIG_IGN);'
              'p=pathlib.Path(sys.argv[1]);(p/"child-ready").write_text(str(os.getpid()));'
              'time.sleep(1.8);(p/"orphan-ran").touch();time.sleep(10)')
    subprocess.Popen([sys.executable, '-c', script, str(fixture)])
    time.sleep(10)
else:
    if mode == 'asset':
        # Real v0.9.3 unpacks a 33,386,945-byte GGUF tokenizer in TMPDIR.
        # Use a sparse file so this never costs bytes proportional to its size.
        with (Path(os.environ['TMPDIR'])/'tokenizer.json').open('wb') as stream:
            stream.truncate(33386945)
    with wave.open(str(out), 'wb') as w:
        w.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        w.writeframes(b'\\x00\\x00' * (48000 if mode == 'too-long' else 2400))
'''


class ConfigTests(unittest.TestCase):
    def test_disabled_does_not_require_any_files_or_model(self):
        self.assertIsNone(Config.parse({}, '/missing'))
        self.assertIsNone(Config.parse({'enabled': False, 'model_path': '/'}, '/missing'))
        for bad in ([], {'enabled': 1}, {'enabled': True, 'unknown': 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Config.parse(bad, '/missing')

    def test_strict_operator_fields_and_bounds(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            (root/'cli').touch(mode=0o700)
            (root/'fixture').touch()
            base = dict(enabled=True, cli_path='cli', model_path='fixture', library_dirs=[str(root)])
            c = Config.parse(base, root)
            self.assertEqual((c.cli_path, c.threads, c.model_path, c.library_dirs),
                             (root/'cli', 4, root/'fixture', (root,)))
            for field, bad in (('threads', True), ('threads', 17), ('max_pending', 0),
                               ('retention_seconds', 0), ('max_text_chars', 4001),
                               ('max_instruct_chars', 1001), ('max_duration_seconds', 181),
                               ('model_path', 'missing'), ('cli_path', 'fixture'),
                               ('library_dirs', [root.name + ':other']), ('library_dirs', str(root)),
                               ('scratch_on_tmpfs', 'true'),
                               ('timeout_seconds', 0), ('max_results', 0), ('gpu', True)):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    Config.parse(dict(base, **{field: bad}), root)


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cli = self.root / 'fixture-cli'
        self.cli.write_text('#!' + sys.executable + '\n' + FAKE)
        self.cli.chmod(0o700)
        self.model = self.root/'model.fixture'
        self.model.write_text('ok')
        self.scratch = self.root/'scratch'
        self.scratch.mkdir(mode=0o700)
        self.cfg = Config.parse(dict(enabled=True, cli_path=str(self.cli), model_path=str(self.model),
                                     library_dirs=[str(self.root)], max_duration_seconds=1), self.root)
        self.request = dict(task_id=str(uuid4()), text='  Ω，原句\n换行。  ', seed=2747, instruct='起轻，收稳。')

    def render(self, stop=None, cfg=None):
        return BreezeCPU(cfg or self.cfg).render(self.request, self.scratch, stop or Event())

    def test_private_verbatim_request_and_cpu_only(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {'TEST_TTS_SENTINEL': 'never inherit'}):
            wav = self.render()
        self.assertTrue(wav.startswith(b'RIFF'))
        observed = json.loads((self.root/'observed.json').read_text())
        self.assertEqual(observed['item'], {
            'id': self.request['task_id'], 'text': self.request['text'], 'seed': 2747,
            'options': {'instruct': self.request['instruct']},
        })
        argv = observed['argv']
        self.assertEqual((argv[argv.index('--backend')+1], argv[argv.index('--family')+1]), ('cpu', 'breeze_tts'))
        self.assertNotIn(self.request['text'], str(argv))
        self.assertNotIn(self.request['instruct'], str(argv))
        self.assertEqual((observed['input_perms'], observed['scratch_perms']), (0o600, 0o700))
        self.assertEqual((observed['threads'], observed['library_path'], observed['test_secret']),
                         ('4', str(self.root), None))
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_no_instruct_and_reserved_voice_is_not_sent_to_cli(self):
        self.request.update(instruct=None, voice_id='future-voice')
        self.render()
        observed = json.loads((self.root/'observed.json').read_text())
        self.assertEqual(set(observed['item']), {'id', 'text', 'seed'})
        self.assertNotIn('future-voice', str(observed))

    def test_model_tokenizer_scratch_can_exceed_tighter_wav_limit(self):
        self.model.write_text('asset')
        self.assertTrue(self.render().startswith(b'RIFF'))
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_unusable_outputs_fail_without_leaking_transcript_or_temp_files(self):
        for mode in ('nonzero', 'symlink', 'fifo', 'garbage', 'too-long', 'large', 'oversize-temp'):
            self.model.write_text(mode)
            with self.subTest(mode=mode):
                with self.assertRaises(RenderError) as raised:
                    self.render()
                if mode in ('large', 'nonzero', 'oversize-temp'):
                    self.assertIn(raised.exception.code, ('tts_cli_failed', 'output_invalid'))
                else:
                    self.assertEqual(raised.exception.code, 'output_invalid')
                self.assertNotIn(self.request['text'], str(raised.exception))
                self.assertEqual(list(self.scratch.iterdir()), [])

    def test_timeout_kills_own_process_group(self):
        self.model.write_text('stall')
        with self.assertRaises(RenderError) as exc:
            self.render(cfg=replace(self.cfg, timeout_seconds=1))
        self.assertEqual(exc.exception.code, 'tts_timeout')
        self.assertTrue((self.root/'child-ready').exists())
        time.sleep(1.1)
        self.assertFalse((self.root/'orphan-ran').exists())

    def test_stop_interrupts_before_execution_and_during_inference(self):
        stop = Event()
        stop.set()
        with self.assertRaises(RenderError) as exc:
            self.render(stop)
        self.assertEqual(exc.exception.code, 'tts_interrupted')
        self.assertFalse((self.root/'observed.json').exists())
        self.model.write_text('stall')
        stop.clear()

        def halt():
            deadline = time.monotonic() + 5
            while not (self.root/'child-ready').exists() and time.monotonic() < deadline:
                time.sleep(.02)
            stop.set()

        helper = Thread(target=halt)
        helper.start()
        self.addCleanup(helper.join, 5)
        with self.assertRaises(RenderError) as exc:
            self.render(stop)
        self.assertEqual(exc.exception.code, 'tts_interrupted')
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_killed_owner_cannot_leave_synthesis_running(self):
        self.model.write_text('stall')
        code = '''
import json,sys
from pathlib import Path
from threading import Event
from comfy_workflow_api.workflows.tts.config import Config
from comfy_workflow_api.workflows.tts.executor import BreezeCPU
root = Path(sys.argv[1])
cfg = Config.parse(dict(enabled=True, cli_path='fixture-cli', model_path='model.fixture'), root)
BreezeCPU(cfg).render(dict(task_id=sys.argv[2], text='fixture', seed=1, instruct=None), root/'scratch', Event())
'''
        with subprocess.Popen([sys.executable, '-c', code, str(self.root), self.request['task_id']],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as owner:
            try:
                deadline = time.monotonic() + 5
                while not (self.root/'child-ready').exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue((self.root/'child-ready').exists())
            finally:
                owner.kill()
                owner.wait(3)
        # No parent-side finally is possible after SIGKILL. The private pipe is
        # tied only to this owner; its EOF must have killed the CLI and grandchild.
        time.sleep(2.0)
        self.assertFalse((self.root/'orphan-ran').exists())


if __name__ == '__main__':
    unittest.main()
