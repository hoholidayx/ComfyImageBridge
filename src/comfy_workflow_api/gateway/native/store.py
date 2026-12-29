"""SQLite state and input bytes for native jobs."""
from contextlib import closing, contextmanager
import json
import sqlite3
import time

from ...task_status import TERMINAL, store as observations


class NativeJobStore:
    def __init__(self, home):
        self.database = home / 'jobs.sqlite3'
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    task_id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, workflow TEXT NOT NULL, version TEXT NOT NULL,
                    state TEXT NOT NULL, error_code TEXT, payload TEXT NOT NULL, seed INTEGER NOT NULL,
                    created REAL NOT NULL, next_check REAL NOT NULL DEFAULT 0, result TEXT,
                    UNIQUE(owner, request_key)
                );
                CREATE TABLE IF NOT EXISTS inputs (
                    task_id TEXT NOT NULL, name TEXT NOT NULL, data BLOB, PRIMARY KEY(task_id, name)
                );
                CREATE INDEX IF NOT EXISTS native_request_key ON jobs(request_key);
                CREATE INDEX IF NOT EXISTS native_job_work ON jobs(state, next_check, created);
            """)
            observations.install(db)

    @contextmanager
    def transaction(self, *, immediate=False):
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            if immediate:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def by_key(db, request_key):
        return db.execute('SELECT * FROM jobs WHERE request_key=?', (request_key,)).fetchall()

    @staticmethod
    def pending_count(db):
        return db.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','dispatching','submitted','running','collecting')").fetchone()[0]

    @staticmethod
    def insert(db, task_id, request_key, fingerprint, workflow, version, payload, seed, inputs, context=None):
        # Keep the existing NOT NULL column for rollback. Access and retries are shared across the LAN.
        accepted = time.time()
        db.execute("""INSERT INTO jobs
                     (task_id, owner, request_key, fingerprint, workflow, version, state, payload, seed, created)
                     VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
                   (task_id, 'local', request_key, fingerprint, workflow, version, json.dumps(payload), seed, accepted))
        observations.accept(db, task_id, context or {'kind': 'video', 'workflow': workflow},
                            [version, context, sorted(inputs)] if context else None, accepted)
        db.executemany('INSERT INTO inputs VALUES (?, ?, ?)', ((task_id, name, data) for name, data in inputs.items()))

    @staticmethod
    def find(db, task_id):
        return db.execute('SELECT * FROM jobs WHERE task_id=?', (task_id,)).fetchone()

    def list(self, limit, before, request_key):
        with self.transaction() as db:
            if request_key is not None:
                return self.by_key(db, request_key)
            return db.execute('SELECT rowid, * FROM jobs WHERE rowid<? ORDER BY rowid DESC LIMIT ?',
                              (before, limit+1)).fetchall()

    @staticmethod
    def cancel(db, task_id):
        db.execute("UPDATE jobs SET state='cancelled', error_code=NULL WHERE task_id=?", (task_id,))
        db.execute('UPDATE inputs SET data=NULL WHERE task_id=?', (task_id,))
        observations.finish(db, task_id, 'cancelled', time.time())

    def update(self, task_id, state, error, delay, result, *, confirmed=None):
        with self.transaction(immediate=True) as db:
            now = time.time()
            previous = db.execute('SELECT state FROM jobs WHERE task_id=?', (task_id,)).fetchone()[0]
            if previous == 'running' and state in ('submitted', 'dispatching'):
                state = 'running'  # The live execution event arrived before the runner's receipt.
            db.execute('UPDATE jobs SET state=?, error_code=?, next_check=?, result=? WHERE task_id=?',
                       (state, error, now+delay, json.dumps(result) if result else None, task_id))
            if state in TERMINAL:
                observations.finish(db, task_id, state, now)
            elif state == 'unknown':
                observations.unconfirmed(db, task_id, error)
            elif state != previous or confirmed is not None or error:
                observations.observe(db, task_id, reason=error, observed=confirmed,
                                     phase='verifying' if state == 'collecting' else None,
                                     started=(confirmed or now) if state == 'running' else None)
            if state in ('running', 'submitted', 'completed', 'failed', 'unknown'):
                db.execute('UPDATE inputs SET data=NULL WHERE task_id=?', (task_id,))

    def pending(self):
        with self.transaction() as db:
            return db.execute("SELECT task_id, created FROM jobs WHERE state='queued' AND next_check<=? "
                              "ORDER BY created, task_id LIMIT 1", (time.time(),)).fetchone()

    def latest_pending_created(self):
        with self.transaction() as db:
            return db.execute("SELECT max(created) FROM jobs WHERE state='queued'").fetchone()[0]

    def observing(self, skip_local=False):
        with self.transaction() as db:
            return db.execute(
                "SELECT * FROM jobs WHERE state IN ('dispatching','submitted','running','collecting','unknown') "
                "AND next_check<=? AND (?=0 OR json_extract(payload,'$.continuation.action') IS NOT 'finalize') "
                "ORDER BY next_check, created, task_id LIMIT 1", (time.time(), int(skip_local))).fetchone()

    def claim(self, task_id):
        with self.transaction(immediate=True) as db:
            row = db.execute('SELECT * FROM jobs WHERE task_id=?', (task_id,)).fetchone()
            claimed = db.execute("UPDATE jobs SET state='dispatching', error_code=NULL WHERE task_id=? AND state='queued'",
                                 (task_id,)).rowcount
            if not claimed:
                return None
            observations.observe(db, task_id)
            db.execute('UPDATE task_observations SET dispatch_at=?,submitted_at=NULL WHERE task_id=?', (time.time(), task_id))
            inputs = {item['name']: item['data'] for item in
                      db.execute('SELECT name, data FROM inputs WHERE task_id=?', (task_id,))}
            return row, inputs
