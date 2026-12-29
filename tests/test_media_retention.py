"""Offline fixtures for the standalone Mini/Windows media maintenance job."""
from pathlib import Path
import json
import os
import sqlite3
import tempfile
import time
import unittest
from uuid import uuid4
from unittest.mock import patch

from scripts import media_retention as m


def create(path, content=b'data'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


class RetentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.new = int(time.time()) - 300
        self.old = self.new - 8 * m.DAY
        self.key = str(uuid4())
        self.other = str(uuid4())

    def plugin(self, kind):
        folder = self.home / ('.pi/agent/pi-' + kind + '-generation')
        create(folder/'config.json', b'{"bots":{"agent":{}}}')
        db = sqlite3.connect(folder/'tasks.sqlite')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE jobs(id,stage,outputFile,metadata,updatedAt,deliveredAt,request,owner);
            CREATE TABLE tasks(id,data,owner,plan);
            CREATE TABLE cache(key,wav);
        """)
        return folder, db, self.home/'.orca/bots/agent/scratch'/kind

    def mini(self, **kw):
        job = m.Sweep(**kw)
        job.pi(self.home)
        self.assertEqual(job.errors, [])
        return job.count

    def test_mini_7_days_and_once(self):
        folder, db, dest = self.plugin('image')
        path = create(dest/self.key/'01.png')
        extra = create(dest/self.key/'02.png')
        mine = create(dest/self.key/'selected.png')
        source = create(folder/'inputs'/self.key/'01.jpg')
        with db:
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,NULL)", (
                self.key, 'ready', str(path), '{"additional":[{"format":"png"}]}',
                self.new*1000, self.new*1000, '{}'))
        self.assertEqual(self.mini()['image_inputs'], 1)
        self.assertTrue(source.exists())
        self.mini(apply=True)
        self.assertFalse(source.exists())
        self.assertTrue(path.exists())
        self.mini(apply=True, before=self.new-1)
        self.assertTrue(extra.exists())
        self.mini(apply=True, before=self.new+1)
        self.assertFalse(path.exists() or extra.exists())
        self.assertTrue(mine.exists())
        self.assertEqual(self.mini(apply=True)['bytes'], 0)
        self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)

    def test_protect_async_but_expire_sync(self):
        _, db, dest = self.plugin('image')
        files = []
        for state, sync, delivered, owner in [('ready', False, None, None),
                ('ready', True, None, None), ('uncertain', False, self.old, None),
                ('ready', False, self.old, 'busy'), ('queued', False, None, None)]:
            key = str(uuid4())
            path = create(dest/key/'01.png')
            files.append(path)
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)", (key, state, str(path), None,
                       self.old*1000, delivered, json.dumps({'sync':sync}), owner))
        db.commit()
        self.mini(apply=True)
        self.assertEqual([p.exists() for p in files], [True, False, True, True, True])

    def test_video_delivery_and_foreign_paths(self):
        folder, db, dest = self.plugin('video')
        files = []
        for stage in ['done','notify','wake','download','foreign']:
            key = str(uuid4())
            out = create((dest if stage != 'foreign' else self.home)/(key+'.mp4'))
            source = create(folder/'inputs'/key/'0.png')
            files.append((out, source))
            data = dict(id=key, file=str(out), state='completed', delivered=self.old*1000,
                        stage='done' if stage == 'foreign' else stage)
            db.execute("INSERT INTO tasks VALUES(?,?,NULL,NULL)", (key, json.dumps(data)))
        db.commit()
        self.mini(apply=True)
        self.assertEqual([[x.exists() for x in pair] for pair in files], [[False,False]]+[[True,True]]*4)

    def test_tts_does_not_break_resume(self):
        _, db, dest = self.plugin('tts')
        out = create(dest/(self.key+'.wav'))
        review = create(dest/(self.key+'.part-1-123.wav'))
        with db:
            db.execute("INSERT INTO cache VALUES('key','wav')")
            db.execute("INSERT INTO tasks VALUES(?,?,NULL,'plan')",
                       (self.key,json.dumps(dict(state='review',stage='done',finished=self.old*1000))))
        self.assertEqual(self.mini(apply=True)['cache_busy'], 1)
        self.assertTrue(review.exists())
        with db:
            db.execute("UPDATE tasks SET data=?, plan=NULL", (json.dumps(dict(id=self.key,
                state='completed',stage='done',file=str(out),finished=self.new*1000,delivered=self.new*1000)),))
        self.assertEqual(self.mini(apply=True)['segments'], 1)
        self.assertTrue(out.exists())
        self.assertFalse(review.exists())

    def windows(self):
        self.b = self.home/'bridge'
        self.u = self.home/'comfy'
        self.inp = self.u/'runtime/ComfyUI_windows_portable/ComfyUI/input'
        self.inp.mkdir(parents=True)
        (self.u/'output').mkdir()
        databases = []
        for name in ('image-jobs','gateway'):
            root = self.b/'data'/name
            root.mkdir(parents=True)
            db = sqlite3.connect(root/'jobs.sqlite3')
            self.addCleanup(db.close)
            db.executescript("""
                CREATE TABLE jobs(task_id TEXT PRIMARY KEY,backend_id,workflow,state,ended,result,png,error_code);
                CREATE TABLE task_observations(task_id,ended);
                CREATE TRIGGER expire AFTER UPDATE OF state ON jobs WHEN NEW.state='expired'
                BEGIN DELETE FROM task_observations WHERE task_id=NEW.task_id; END;
            """)
            databases.append(db)
        return databases

    def win(self, apply=True, **kw):
        job = m.Sweep(apply, **kw)
        job.windows(self.b,self.u)
        self.assertEqual(job.errors, [])
        return job.count

    def test_windows_uses_backend_id_and_protects_pins(self):
        db,_ = self.windows()
        folder = self.b/'data/runs'/self.other
        pin = create(folder/'.result-pinned')
        image = create(folder/'outputs/1.png')
        original = create(self.inp/'comfy-workflow-api'/self.other/'1.png')
        untracked = create(self.inp/'comfy-workflow-api'/self.key/'1.png')
        with db:
            db.execute("INSERT INTO jobs VALUES(?,?,NULL,'completed',?,'json','png',NULL)",
                       (self.key,self.other,self.new))
        self.win()
        self.assertTrue(image.exists())
        pin.unlink()
        self.win()
        self.assertFalse(image.exists() or original.exists())
        self.assertEqual(db.execute('select state,png from jobs').fetchone(), ('completed','png'))
        with db:
            db.execute('UPDATE jobs SET ended=?',(self.old,))
        self.win(False)
        self.assertEqual(db.execute('select png from jobs').fetchone(), ('png',))
        self.win()
        self.assertEqual(db.execute('select state,png from jobs').fetchone(), ('expired',None))
        self.assertTrue(untracked.exists())

    def test_windows_video_reentry_and_state(self):
        _,db = self.windows()
        folder = self.b/'data/omni-runs'/self.key
        file = create(folder/'result.mp4')
        preview = create(self.u/'output/video/comfy-bridge-dwd'/self.key/'clip_001_.mp4')
        extra = create(folder/'user.mp4')
        with db:
            db.execute("INSERT INTO jobs VALUES(?,NULL,'h3-dwd-fl2va-v1','running',NULL,'json',NULL,NULL)",(self.key,))
            db.execute("INSERT INTO task_observations VALUES(?,?)",(self.key,self.new))
        self.win()
        self.assertTrue(preview.exists())
        with db:
            db.execute("UPDATE jobs SET state='completed'")
        self.win(protect=[self.key])
        self.assertTrue(preview.exists())
        self.win()
        self.assertFalse(preview.exists())
        self.assertTrue(file.exists())
        self.win(before=self.new+1)
        self.assertEqual(db.execute('select state,error_code from jobs').fetchone(),('expired','result_expired'))
        self.assertFalse(file.exists())
        create(file)
        self.win()
        self.assertFalse(file.exists())
        self.assertTrue(extra.exists())

    def test_rotation_links_and_cutoff(self):
        with self.assertRaises(ValueError):
            m.Sweep(before=time.time()+100)
        log = create(self.home/'test.log')
        with patch.object(m,'LOG_SIZE',8):
            for i in range(6):
                log.write_bytes(bytes([i])*12)
                m.Sweep(True).rotate(log)
        self.assertEqual(log.stat().st_size,0)
        self.assertEqual((self.home/'test.log.3').read_bytes(),bytes([3])*8)
        self.assertFalse((self.home/'test.log.4').exists())
        file = create(self.home/'outside/01.png')
        link = self.home/'test'
        try:
            link.symlink_to(file.parent,target_is_directory=True)
        except OSError:
            self.skipTest('symlinks unavailable')
        m.Sweep(True).files(link,r'01\.png','test')
        self.assertTrue(file.exists())

    def test_studio_only_rotates_speech_and_keeps_append_writers(self):
        logs = self.home / 'workspace/tts-runtime/logs'
        path = create(logs/'speech.log', b'0123456789')
        unrelated = [create(logs/name) for name in ('speech.json', 'speech.lock', 'voice.wav', 'other.log')]
        archive = logs/'speech.log.1'
        with patch.object(m, 'LOG_SIZE', 8), path.open('ab', buffering=0) as writer:
            m.Sweep().studio(self.home)
            self.assertFalse(archive.exists())
            with patch.object(m.os, 'fsync', side_effect=lambda _: writer.write(b'live')):
                m.Sweep(True).studio(self.home)
            writer.write(b'!')
            self.assertEqual(archive.read_bytes(), b'23456789')
            self.assertEqual(path.read_bytes(), b'live!')
            m.Sweep(True).studio(self.home)
            self.assertFalse((logs/'speech.log.2').exists())
        self.assertEqual([p.read_bytes() for p in unrelated], [b'data'] * 4)

    def test_linked_archive_does_not_truncate_active_log(self):
        logs = self.home / 'workspace/tts-runtime/logs'
        path = create(logs/'speech.log', b'0123456789')
        other = create(logs/'unrelated')
        os.link(other, logs/'speech.log.1')
        with patch.object(m, 'LOG_SIZE', 8), self.assertRaises(ValueError):
            m.Sweep(True).studio(self.home)
        self.assertEqual(path.read_bytes(), b'0123456789')
        self.assertEqual(other.read_bytes(), b'data')


if __name__ == '__main__':
    unittest.main()
