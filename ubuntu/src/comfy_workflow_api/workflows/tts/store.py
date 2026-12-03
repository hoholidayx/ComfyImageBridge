"""Transactional CPU audio queue. A tiny durable marker bridges the host sleep guard."""
from contextlib import closing, contextmanager
import json
import os
import sqlite3
import time


class TTSError(RuntimeError):
    """Public errors contain no request text, private paths or subprocess diagnostics."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


_FIELDS = 'task_id, fingerprint, state, seed, profile, voice, created, started, ended, error_code'


class Store:
    def __init__(self, home):
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.home = home
        self.database = home / 'jobs.sqlite3'
        self.awake = home / 'work.pending'
        with self.db() as db:
            if not db.execute('PRAGMA page_count').fetchone()[0]:
                db.execute('PRAGMA auto_vacuum=INCREMENTAL')
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    task_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                    seed INTEGER NOT NULL, profile TEXT NOT NULL, voice TEXT,
                    text TEXT, instruct TEXT, created REAL NOT NULL, started REAL, ended REAL,
                    error_code TEXT, metadata TEXT, wav BLOB
                );
                CREATE INDEX IF NOT EXISTS tts_state_created ON jobs(state, created);
                CREATE INDEX IF NOT EXISTS tts_state_ended ON jobs(state, ended);
            """)

    @contextmanager
    def db(self, *, write=False):
        with closing(sqlite3.connect(self.database, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute('PRAGMA secure_delete=ON')
                db.execute('BEGIN IMMEDIATE')
            yield db

    def _mark(self):
        if self.awake.exists():
            return
        self.awake.touch(mode=0o600)
        descriptor = os.open(self.home, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def reconcile_marker(self):
        # Only clear AFTER the final state commit. Taking the writer lock here
        # excludes new accepts between our observation and unlink. A crash can
        # leave an extra inhibitor, never an accepted task without one.
        with self.db(write=True) as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():
                self._mark()
            else:
                self.awake.unlink(missing_ok=True)

    def find(self, task):
        with self.db() as db:
            return db.execute(f'SELECT {_FIELDS} FROM jobs WHERE task_id=?', (task,)).fetchone()

    def accept(self, task, fingerprint, seed, profile, voice, text, instruct, limit, ready):
        with self.db(write=True) as db:
            row = db.execute(f'SELECT {_FIELDS} FROM jobs WHERE task_id=?', (task,)).fetchone()
            if row is not None:
                return row
            # A frontend can spend seconds acquiring the idle inhibitor. Fence
            # stale accepts against a worker restart/rollback while holding
            # the same writer lock used to retire this lane's pending work.
            if not ready():
                raise TTSError('worker_unavailable', 'The CPU speech worker is stopping or its configuration changed')
            if db.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0] >= limit:
                raise TTSError('queue_full', 'The CPU speech queue is full; retry later with the same request ID')
            db.execute("""INSERT INTO jobs(task_id,fingerprint,seed,profile,voice,text,instruct,created,state)
                          VALUES(?,?,?,?,?,?,?,?,'queued')""",
                       (task, fingerprint, seed, profile, voice, text, instruct, time.time()))
            self._mark()
            return db.execute(f'SELECT {_FIELDS} FROM jobs WHERE task_id=?', (task,)).fetchone()

    def claim(self):
        # Read-only fast path keeps an empty queue from writing periodically.
        with self.db() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE state='queued' LIMIT 1").fetchone():
                return None
        with self.db(write=True) as db:
            row = db.execute("""SELECT task_id,text,instruct,seed FROM jobs WHERE state='queued'
                                ORDER BY created,task_id LIMIT 1""").fetchone()
            if row is not None:
                db.execute("UPDATE jobs SET state='running',started=? WHERE task_id=?", (time.time(), row['task_id']))
            return dict(row) if row is not None else None

    def recover(self, *, disabled=False):
        reason = 'tts_disabled' if disabled else 'tts_interrupted'
        states = "('running','queued')" if disabled else "('running')"
        with self.db(write=True) as db:
            db.execute(f"""UPDATE jobs SET state='failed',ended=?,error_code=?,text=NULL,instruct=NULL
                           WHERE state IN {states}""", (time.time(), reason))
        self.reconcile_marker()

    def finish(self, task, *, wav=None, metadata=None, code=None):
        with self.db(write=True) as db:
            db.execute("""UPDATE jobs SET state=?,error_code=?,ended=?,text=NULL,instruct=NULL,metadata=?,wav=?
                          WHERE task_id=? AND state='running'""",
                       ('failed' if code else 'completed', code, time.time(),
                        None if metadata is None else json.dumps(metadata), wav, task))
        self.reconcile_marker()

    def result(self, task):
        with self.db() as db:
            return db.execute(f'SELECT {_FIELDS}, metadata, wav FROM jobs WHERE task_id=?', (task,)).fetchone()

    def invalidate(self, task):
        with self.db(write=True) as db:
            db.execute("""UPDATE jobs SET state='failed',error_code='output_invalid',metadata=NULL,wav=NULL
                          WHERE task_id=? AND state='completed'""", (task,))

    def prune(self, keep_seconds, max_results):
        # Expired IDs remain tiny tombstones: a replay is never a second synthesis.
        oldest = time.time() - keep_seconds
        with self.db(write=True) as db:
            changed = db.execute("""UPDATE jobs SET state='expired',error_code='result_expired',metadata=NULL,wav=NULL
                            WHERE state IN ('completed','failed') AND (ended<=? OR task_id IN (
                                SELECT task_id FROM jobs WHERE state IN ('completed','failed')
                                ORDER BY ended DESC,task_id DESC LIMIT -1 OFFSET ?))""",
                                 (oldest, max_results)).rowcount
        if changed:
            with self.db() as db:
                db.execute('PRAGMA incremental_vacuum(256)')
