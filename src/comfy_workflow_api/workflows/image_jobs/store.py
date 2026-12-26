"""SQLite persistence for durable image jobs."""
from contextlib import closing, contextmanager
import json
import sqlite3
import time

from ...task_status import store as observations
from . import ACTIVE
from .request import ImageJobError


class ImageJobStore:
    def __init__(self, home):
        self.home = home
        self.database = home / 'jobs.sqlite3'
        with self.transaction() as db:
            if not db.execute('PRAGMA page_count').fetchone()[0]:
                db.execute('PRAGMA auto_vacuum=INCREMENTAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS jobs (
                    task_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, request TEXT,
                    pose_supported INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, state TEXT NOT NULL, error_code TEXT,
                    backend_id TEXT, prompt_id TEXT, chosen_seed TEXT,
                    next_check REAL DEFAULT 0, uncertain_since REAL, output_wait_since REAL,
                    ended REAL, result TEXT, png BLOB
                );
                CREATE INDEX IF NOT EXISTS jobs_work ON jobs(state, next_check, created);
                CREATE INDEX IF NOT EXISTS jobs_retention ON jobs(state, ended);
                CREATE TABLE IF NOT EXISTS references_png (
                    task_id TEXT NOT NULL, position INTEGER NOT NULL, png BLOB NOT NULL,
                    PRIMARY KEY (task_id, position)
                );
                CREATE TABLE IF NOT EXISTS image_seeds (
                    sha256 TEXT NOT NULL, seed TEXT NOT NULL, PRIMARY KEY (sha256, seed)
                );
            ''')
            observations.install(db)
        with self.transaction(immediate=True) as db:
            # Existing jobs predate PoseStudio and keep their original fingerprints.
            if not any(column['name'] == 'pose_supported' for column in db.execute('PRAGMA table_info(jobs)')):
                db.execute('ALTER TABLE jobs ADD COLUMN pose_supported INTEGER NOT NULL DEFAULT 0')

    @contextmanager
    def transaction(self, *, immediate=False):
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            if immediate:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _find(db, task_id):
        return db.execute('SELECT task_id, fingerprint, pose_supported, state, error_code, prompt_id, created, ended, next_check, '
                          'result, (SELECT context FROM task_observations WHERE task_id=jobs.task_id) AS context '
                          'FROM jobs WHERE task_id=?',
                          (task_id,)).fetchone()

    def find(self, task_id):
        with self.transaction() as db:
            return self._find(db, task_id)

    def accept(self, task_id, fingerprint, request, images, max_pending, *, context=None, cohort=None, pose_supported=False):
        with self.transaction(immediate=True) as db:
            row = self._find(db, task_id)
            if row is not None:
                return row
            pending = db.execute('SELECT count(*) FROM jobs WHERE state IN (?, ?, ?, ?, ?) AND next_check IS NOT NULL',
                                 ACTIVE).fetchone()[0]
            if pending >= max_pending:
                raise ImageJobError('queue_full', 'The image queue is full')
            # A new H3 request can defer its random seed until this transaction owns the key.
            stored = request() if callable(request) else request
            accepted = time.time()
            db.execute("INSERT INTO jobs (task_id, fingerprint, request, created, pose_supported, state) "
                       "VALUES (?, ?, ?, ?, ?, 'pending')", (task_id, fingerprint, stored, accepted, pose_supported))
            observations.accept(db, task_id, context or {'kind': 'image'}, cohort, accepted)
            db.executemany('INSERT INTO references_png VALUES (?, ?, ?)',
                           ((task_id, index, image) for index, image in enumerate(images)))
        return None

    def result(self, task_id):
        with self.transaction() as db:
            return db.execute('SELECT state, error_code, result, png FROM jobs WHERE task_id=?', (task_id,)).fetchone()

    def invalidate_result(self, task_id):
        with self.transaction() as db:
            db.execute("""UPDATE jobs SET state='failed', error_code='output_invalid'
                          WHERE task_id=? AND state='completed'""", (task_id,))
            db.execute('DELETE FROM duration_samples WHERE task_id=?', (task_id,))

    def begin_submission(self, task_id, backend_id, seed, image_hashes):
        with self.transaction() as db:
            forbidden = {int(row[0]) for digest in image_hashes for row in db.execute(
                'SELECT seed FROM image_seeds WHERE sha256=?', (digest,))}
            db.execute("UPDATE jobs SET state='submitting', backend_id=?, chosen_seed=? WHERE task_id=?",
                       (backend_id, None if image_hashes else str(seed), task_id))
            observations.observe(db, task_id)
            db.execute('UPDATE task_observations SET dispatch_at=?,submitted_at=NULL WHERE task_id=?', (time.time(), task_id))
            return forbidden

    def references(self, task_id):
        with self.transaction() as db:
            yield from db.execute('SELECT position, png FROM references_png WHERE task_id=? ORDER BY position',
                                  (task_id,))

    def record_prompt(self, task_id, prompt_id, seed):
        with self.transaction() as db:
            db.execute('UPDATE jobs SET prompt_id=?, chosen_seed=? WHERE task_id=?', (prompt_id, str(seed), task_id))
            db.execute('UPDATE task_observations SET submitted_at=? WHERE task_id=?', (time.time(), task_id))

    def prompt_id(self, task_id):
        with self.transaction() as db:
            return db.execute('SELECT prompt_id FROM jobs WHERE task_id=?', (task_id,)).fetchone()[0]

    @staticmethod
    def progress(db, task_id):
        return db.execute('SELECT backend_id, uncertain_since FROM jobs WHERE task_id=?', (task_id,)).fetchone()

    @staticmethod
    def mark_observed(db, task_id, state, code, since, next_check, *, phase=None, started=None):
        # A socket event can precede the POST response or race a queue poll.
        db.execute("""UPDATE jobs SET state=CASE WHEN ?='queued' AND state='running' THEN state ELSE ? END,
                      error_code=?, uncertain_since=?, next_check=?, request=NULL WHERE task_id=?""",
                   (state, state, code, since, next_check, task_id))
        db.execute('DELETE FROM references_png WHERE task_id=?', (task_id,))
        if state == 'submission_uncertain':
            observations.unconfirmed(db, task_id, code)
            if next_check is None:
                db.execute('UPDATE task_observations SET client_id=NULL,nodes=NULL WHERE task_id=?', (task_id,))
        else:
            observations.observe(db, task_id, phase=phase, reason=code, started=started)

    def phase(self, task_id, phase=None, reason=None):
        with self.transaction() as db:
            observations.observe(db, task_id, phase=phase, reason=reason)

    def finish(self, task_id, state, code, result, png, max_results):
        with self.transaction(immediate=True) as db:
            backend_id = db.execute('SELECT backend_id FROM jobs WHERE task_id=?', (task_id,)).fetchone()[0]
            if result is not None:
                db.execute('INSERT OR IGNORE INTO image_seeds VALUES (?, ?)', (result['sha256'], result['seed_used']))
            ended = time.time()
            db.execute('UPDATE jobs SET state=?, error_code=?, ended=?, request=NULL, result=?, png=? WHERE task_id=?',
                       (state, code, ended, json.dumps(result) if result is not None else None, png, task_id))
            if result is not None:
                db.execute("""UPDATE task_observations SET context=json_set(context,'$.width',?,'$.height',?)
                              WHERE task_id=?""", (result['width'], result['height'], task_id))
            observations.finish(db, task_id, state, ended)
            db.execute('DELETE FROM references_png WHERE task_id=?', (task_id,))
            db.execute("""UPDATE jobs SET state='expired', error_code='result_expired', result=NULL, png=NULL
                          WHERE task_id IN (
                            SELECT task_id FROM jobs WHERE state IN ('completed', 'failed')
                            ORDER BY ended DESC, task_id DESC LIMIT -1 OFFSET ?)""", (max_results,))
            return backend_id

    def vacuum(self):
        with self.transaction() as db:
            db.execute('PRAGMA incremental_vacuum(256)')

    def output_wait_start(self, task_id, now):
        with self.transaction() as db:
            since = db.execute('SELECT output_wait_since FROM jobs WHERE task_id=?', (task_id,)).fetchone()[0]
            since = since if since is not None else now
            db.execute('UPDATE jobs SET output_wait_since=? WHERE task_id=?', (since, task_id))
            return since

    def restore_pending(self, task_id, reason=None, *, next_check=None):
        with self.transaction() as db:
            db.execute("UPDATE jobs SET state='pending', backend_id=NULL, next_check=COALESCE(?, next_check) WHERE task_id=?",
                       (next_check, task_id))
            observations.observe(db, task_id, reason=reason)

    def next_job(self, *, pending=None):
        restriction = '' if pending is None else " AND state='pending'" if pending else " AND state!='pending'"
        with self.transaction() as db:
            return db.execute('SELECT task_id, state, request, backend_id, prompt_id, chosen_seed, error_code, created, '
                              '(SELECT context FROM task_observations WHERE task_id=jobs.task_id) AS context FROM jobs '
                              'WHERE state IN (?, ?, ?, ?, ?) AND next_check<=?' + restriction + ' ORDER BY next_check, created, rowid LIMIT 1',
                              (*ACTIVE, time.time())).fetchone()

    def latest_pending_created(self):
        with self.transaction() as db:
            return db.execute("SELECT max(created) FROM jobs WHERE state='pending'").fetchone()[0]

    def results_to_unpin(self):
        with self.transaction() as db:
            return db.execute("SELECT backend_id, error_code FROM jobs WHERE backend_id IS NOT NULL AND "
                              "(state IN ('completed', 'failed', 'expired') OR next_check IS NULL)").fetchall()
