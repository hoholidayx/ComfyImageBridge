"""Durability, replay, separate power/admission paths and rollback for the CPU speech lane."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4
import wave

from comfy_workflow_api.operations.bridge.worker_control import WorkerControl
from comfy_workflow_api.operations.power import gate
from comfy_workflow_api.queue_demand import protects_work, startup_demand
from comfy_workflow_api.storage import write_json
from comfy_workflow_api.workflows.tts import service
from comfy_workflow_api.workflows.tts.audio import audio_metadata
from comfy_workflow_api.workflows.tts.config import Config
from comfy_workflow_api.workflows.tts.store import TTSError


def raw_wav():
    stream = BytesIO()
    with wave.open(stream, 'wb') as f:
        f.setparams((1, 2, 24000, 0, 'NONE', 'none'))
        f.writeframes(b'\x20\0' * 16)
    return stream.getvalue()


class TTSQueueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.api = SimpleNamespace(root=self.root, data=self.root/'data', settings={'sleep_guard': {'enabled': False}})
        self.config = Config(self.root/'cli', self.root/'model')
        self.lane = service.TTSJobs(self.api, self.config)
        self.key = str(uuid4())

    def send(self, **changes):
        req = dict(request_id=self.key, text='  第一行。\n  不改字！  ', instruct='轻声，最后抬高。', ready=lambda: True)
        return self.lane.submit(**{**req, **changes})

    def assert_code(self, code, fn, *args, **kw):
        with self.assertRaises(TTSError) as result:
            fn(*args, **kw)
        self.assertEqual(result.exception.code, code)

    def finish(self, key, wav=None):
        wav = raw_wav() if wav is None else wav
        self.lane.store.finish(key, wav=wav, metadata=audio_metadata(wav))

    def test_concurrent_idempotency_random_seed_and_conflicts(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.send(voice_id='A_01'), range(12)))
        seed = results[0]['seed']
        self.assertTrue(all(r['task_id'] == self.key and r['seed'] == seed for r in results))
        status = self.lane.status(self.key)
        self.assertEqual(status['voice_id_requested'], 'A_01')
        self.assertIsNone(status['voice_id_applied'])
        self.assertFalse(status['voice_selection_supported'])
        self.assertNotIn('text', status)
        for k, val in [('text', '第一行。'), ('instruct', '变了'), ('voice_id', None), ('seed', seed),
                       ('profile', 'gpu-comfy')]:
            self.assert_code('request_conflict', self.send, **{'voice_id':'A_01', k:val})
        with self.lane.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
        # Reconnect to the same store after stopping the worker; replay is read-only.
        self.lane = service.TTSJobs(self.api, self.config)
        self.assertEqual(self.send(voice_id='A_01', ready=lambda: False)['seed'], seed)
        self.assertTrue(protects_work(self.api.data))
        with startup_demand(self.api.data) as when:
            self.assertIsNone(when)
        request = self.lane.store.claim()
        self.assertEqual(request['text'], '  第一行。\n  不改字！  ')
        self.assertEqual(request['instruct'], '轻声，最后抬高。')
        self.finish(self.key)
        self.assertFalse(protects_work(self.api.data))
        with self.lane.store.db() as db:
            self.assertEqual(tuple(db.execute('SELECT text,instruct FROM jobs').fetchone()), (None, None))

    def test_queue_pressure_limits_and_no_profile_fallback(self):
        self.lane = service.TTSJobs(self.api, replace(self.config, max_pending=1, max_text_chars=32))
        for bad in ('', '   ', '\0', 'x'*33, '\ud800'):
            self.assert_code('invalid_request', self.send, text=bad)
        for bad in ('../voice', '', 'x'*65):
            self.assert_code('invalid_request', self.send, voice_id=bad)
        self.assert_code('invalid_request', self.send, request_id='../audio')
        self.assert_code('profile_disabled', self.send, profile='gpu-comfy')
        self.assert_code('profile_not_found', self.send, profile='my-gpu')
        self.assert_code('worker_unavailable', self.send, ready=lambda: False)
        self.assertFalse(protects_work(self.api.data))
        self.send()
        self.assert_code('queue_full', self.send, request_id=str(uuid4()))
        self.assert_code('result_not_ready', self.lane.result, self.key)
        self.lane.store.claim()
        self.assert_code('queue_full', self.send, request_id=str(uuid4()))
        self.assertIsNone(self.lane.store.claim())
        self.finish(self.key)
        self.assertEqual(self.lane.result(self.key)[0]['mime_type'], 'audio/wav')

    def test_crash_recovery_keeps_queued_and_never_relabels_partial_wav(self):
        first = self.send(seed=42)
        running = self.lane.store.claim()
        self.assertEqual(first['seed'], running['seed'])
        second = str(uuid4())
        self.send(request_id=second, seed=0)
        scratch = self.lane.store.home / ('run-'+self.key)
        scratch.mkdir()
        (scratch/'partial.wav').write_bytes(b'RIFF')
        repaired = service.TTSJobs(self.api, self.config)
        repaired.store.recover()
        service._clean_scratch(repaired.store.home)
        self.assertFalse(scratch.exists())
        self.assertEqual(repaired.status(self.key)['error_code'], 'tts_interrupted')
        self.assert_code('tts_interrupted', repaired.result, self.key)
        self.assertEqual(repaired.status(second)['state'], 'queued')
        self.assertTrue(protects_work(self.api.data))
        self.assertEqual(repaired.store.claim()['seed'], 0)
        self.finish(second)
        self.assertFalse(protects_work(self.api.data))
        self.assertEqual(self.lane.result(second)[1], raw_wav())

    def test_corrupt_or_expired_results_never_return_audio_or_rerun(self):
        self.send()
        self.lane.store.claim()
        self.finish(self.key)
        with self.lane.store.db(write=True) as db:
            db.execute("UPDATE jobs SET wav=zeroblob(48)")
        self.assert_code('output_invalid', self.lane.result, self.key)
        self.assertEqual(self.lane.status(self.key)['state'], 'failed')
        for i in range(3):
            key = str(uuid4())
            self.send(request_id=key)
            self.lane.store.claim()
            self.finish(key)
        self.lane.store.prune(86400, 1)
        self.assert_code('result_expired', self.lane.result, self.key)
        self.assertEqual(self.send()['state'], 'expired')
        with self.lane.store.db(write=True) as db:
            db.execute('UPDATE jobs SET ended=1 WHERE task_id=?', (key,))
        self.assert_code('result_expired', self.lane.result, key)
        self.assertIsNone(self.lane.store.claim())

    def test_corrupt_record_or_existing_directory_is_not_used_for_render_or_removed(self):
        self.send()
        bad = 'bad/../../sibling'
        with self.lane.store.db(write=True) as db:
            db.execute('UPDATE jobs SET task_id=? WHERE task_id=?', (bad, self.key))
        request = self.lane.store.claim()
        untouched = self.lane.store.home.parent / 'sibling'
        untouched.mkdir()
        (untouched/'keep').touch()
        self.lane._run_one(request, Event())
        self.assertTrue((untouched/'keep').is_file())
        self.assertEqual(self.lane.store.find(bad)['error_code'], 'invalid_task_record')
        new = str(uuid4())
        self.send(request_id=new)
        request = self.lane.store.claim()
        existing = self.lane.store.home / ('run-' + new)
        existing.mkdir()
        (existing/'keep').touch()
        self.lane._run_one(request, Event())
        self.assertTrue((existing/'keep').is_file())
        self.assertEqual(self.lane.status(new)['error_code'], 'tts_io_failed')

    def test_tmpfs_uses_only_private_stable_job_paths_and_cleans_on_restart(self):
        mount = self.root/'test-tmpfs'
        mount.mkdir()
        config = replace(self.config, scratch_on_tmpfs=True)
        with patch.object(service, '_TMPFS', mount), patch.object(service, '_is_tmpfs', return_value=False):
            with self.assertRaises(OSError):
                service.TTSJobs(self.api, config)
        with patch.object(service, '_TMPFS', mount), patch.object(service, '_is_tmpfs', return_value=True):
            active = service.TTSJobs(self.api, config)
            self.assertEqual(active.scratch_home.parent, mount)
            self.assertEqual(active.scratch_home.stat().st_mode & 0o777, 0o700)
            self.assertEqual(service.TTSJobs(self.api, config).scratch_home, active.scratch_home)
            stale = active.scratch_home/('run-'+self.key)
            stale.mkdir()
            unrelated = active.scratch_home/'outside'
            unrelated.mkdir()
            service._clean_all_scratch(active.store.home)
            self.assertFalse(stale.exists())
            self.assertTrue(unrelated.exists())
            other = self.root/'other'
            active.scratch_home.rename(other)
            active.scratch_home.symlink_to(other, target_is_directory=True)
            service._clean_all_scratch(active.store.home)
            self.assertTrue((other/'outside').is_dir())
            with self.assertRaises(OSError):
                service.TTSJobs(self.api, config)

    def test_worker_rollback_between_inhibitor_and_commit_drops_no_new_markers(self):
        checks = iter([True, False])
        self.assert_code('worker_unavailable', self.send, ready=lambda: next(checks))
        self.assertFalse(protects_work(self.api.data))
        self.assertIsNone(self.lane.store.find(self.key))

    def test_fence_sleep_and_refuse_admission_without_starting_gpu(self):
        write_json(self.api.data/'sleep-cycle/state.json', {'boot_id':gate.boot_id() or 'x',
                                                           'cycle_token':'prior', 'phase':'sleeping'})
        self.assert_code('sleep_unavailable', self.send)
        self.assertIsNone(self.lane.store.find(self.key))
        self.assertFalse(protects_work(self.api.data))
        with startup_demand(self.api.data, reserve=True) as demand:
            self.assertIsNone(demand)

    def test_rollback_is_idempotent_and_disabled_does_not_initialize_store(self):
        self.send()
        self.lane.store.claim()
        second = str(uuid4())
        self.send(request_id=second)
        service.quiesce_unavailable(self.api.data)
        service.quiesce_unavailable(self.api.data)
        self.assertFalse(protects_work(self.api.data))
        self.assertEqual(self.lane.status(self.key)['error_code'], 'tts_disabled')
        self.assertEqual(self.lane.status(second)['error_code'], 'tts_disabled')
        self.api.data = self.root/'unused'
        self.api.settings['tts'] = {'enabled':False, 'cli_path':'no-such-exe'}
        self.assertIsNone(service.create_lane(self.api))
        service.quiesce_unavailable(self.api.data)
        self.assertFalse(self.api.data.exists())
        self.api.settings['tts'] = {'enabled':True}
        self.assertEqual(service.create_lane(self.api).code, 'tts_misconfigured')
        self.assertFalse(self.api.data.exists())

    def test_corrupt_speech_store_does_not_interrupt_gpu_demand_or_discovery(self):
        self.lane.store.database.write_bytes(b'broken fixture db')
        self.assertFalse(protects_work(self.api.data))
        with startup_demand(self.api.data, reserve=True) as when:
            self.assertIsNone(when)
        with patch.object(service.Config, 'parse', return_value=self.config):
            self.assertEqual(service.create_lane(self.api).code, 'tts_storage_unavailable')
        self.lane.store.awake.touch()
        self.assertTrue(protects_work(self.api.data))  # fail closed on existing commitment
        with startup_demand(self.api.data, reserve=True) as when:
            self.assertIsNone(when)

    def test_worker_setting_mismatch_is_scoped_to_cpu_admission(self):
        core = {'data_dir': str(self.api.data), 'mcp': {}}
        a = WorkerControl(self.root, dict(core, tts={'enabled':True,'threads':4}))
        b = WorkerControl(self.root, dict(core, tts={'enabled':True,'threads':8}))
        self.assertEqual(a.config_hash, b.config_hash)
        self.assertNotEqual(a.tts_hash, b.tts_hash)
        write_json(a.state_file, {'tts_hash':a.tts_hash})
        with patch.object(WorkerControl, 'ready', return_value=True):
            self.assertTrue(a.tts_ready())
            self.assertFalse(b.tts_ready())
