"""Durable native jobs and shared dispatch to registered workflow runners."""
from contextlib import closing, contextmanager
import fcntl
from hashlib import sha256
import json
import secrets
import sqlite3
import time
import uuid

from ..backend import BackendBusy, BackendUnavailable


class JobError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


@contextmanager
def gpu_slot(path, *, shared=False):
    # Closing just this descriptor leaves the lock with an inherited guarded worker.
    with path.open('ab') as lock:
        try:
            fcntl.flock(lock, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield lock


class Jobs:
    def __init__(self, data, runners, max_pending):
        self.home = data / 'gateway'
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.slot = self.home / 'gpu.lock'
        self.database = self.home / 'jobs.sqlite3'
        self.runners = {runner.workflow: runner for runner in runners}
        self.max_pending = max_pending
        with self._db() as db:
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
                CREATE INDEX IF NOT EXISTS native_job_work ON jobs(state, next_check, created);
            """)

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    @staticmethod
    def _public(row):
        item = {key: row[key] for key in ('task_id', 'workflow', 'version', 'state', 'created')}
        if row['error_code'] is not None:
            item['error_code'] = row['error_code']
        if row['result'] is not None:
            item['result'] = json.loads(row['result'])
        return item

    @staticmethod
    def _check_admission(runner, payload):
        check = getattr(runner, 'check_admission', None)
        if check is not None:
            check(payload)

    def submit(self, owner, request_key, workflow, payload):
        if workflow not in self.runners:
            raise JobError(400, 'unknown_workflow', 'Workflow is not enabled')
        runner = self.runners[workflow]
        try:
            normalized, inputs = runner.normalize(payload)
        except ValueError as exc:
            raise JobError(400, 'invalid_request', str(exc)) from exc
        signature = json.dumps([workflow, normalized, {key: sha256(data).hexdigest() for key, data in inputs.items()}],
                               sort_keys=True, separators=(',', ':'))
        fingerprint = sha256(signature.encode()).hexdigest()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM jobs WHERE owner=? AND request_key=?', (owner, request_key)).fetchone()
            if row:
                if row['fingerprint'] != fingerprint:
                    raise JobError(409, 'request_conflict', 'Idempotency key is already bound to other inputs')
                return self._public(row)
            self._check_admission(runner, normalized)
            pending = db.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','dispatching','submitted','running','collecting')").fetchone()[0]
            if pending >= self.max_pending:
                raise JobError(429, 'queue_full', 'The Bridge native task queue is full')
            task_id = str(uuid.uuid4())
            db.execute("""INSERT INTO jobs
                         (task_id, owner, request_key, fingerprint, workflow, version, state, payload, seed, created)
                         VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
                       (task_id, owner, request_key, fingerprint, workflow, runner.version, json.dumps(normalized),
                        secrets.randbelow(2**31), time.time()))
            db.executemany('INSERT INTO inputs VALUES (?, ?, ?)',
                           ((task_id, name, data) for name, data in inputs.items()))
            return self._public(db.execute('SELECT * FROM jobs WHERE task_id=?', (task_id,)).fetchone())

    @staticmethod
    def _owned(db, owner, task_id):
        row = db.execute('SELECT * FROM jobs WHERE owner=? AND task_id=?', (owner, task_id)).fetchone()
        if row is None:
            raise JobError(404, 'task_not_found', 'Task was not found')
        return row

    def status(self, owner, task_id):
        with self._db() as db:
            return self._public(self._owned(db, owner, task_id))

    def list(self, owner, limit, before, request_key):
        with self._db() as db:
            if request_key is not None:
                rows = db.execute('SELECT * FROM jobs WHERE owner=? AND request_key=?', (owner, request_key))
                return {'items': [self._public(row) for row in rows], 'next_cursor': None}
            rows = db.execute('SELECT rowid, * FROM jobs WHERE owner=? AND rowid<? ORDER BY rowid DESC LIMIT ?',
                              (owner, before, limit+1)).fetchall()
            return {'items': [self._public(row) for row in rows[:limit]],
                    'next_cursor': rows[limit-1]['rowid'] if len(rows) > limit else None}

    def cancel(self, owner, task_id):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._owned(db, owner, task_id)
            if row['state'] == 'cancelled':
                return self._public(row)
            if row['state'] != 'queued':
                raise JobError(409, 'task_already_dispatched', 'Only waiting tasks can be cancelled')
            db.execute("UPDATE jobs SET state='cancelled', error_code=NULL WHERE task_id=?", (task_id,))
            db.execute('UPDATE inputs SET data=NULL WHERE task_id=?', (task_id,))
            return self._public(self._owned(db, owner, task_id))

    def result(self, owner, task_id):
        with self._db() as db:
            row = self._owned(db, owner, task_id)
            if row['state'] != 'completed':
                raise JobError(409, 'result_not_ready', 'The task result is not ready')
            path = self.runners[row['workflow']].result_path(task_id)
            metadata = json.loads(row['result'])
        if path.is_symlink() or not path.is_file() or path.stat().st_size != metadata['bytes']:
            raise JobError(409, 'result_unavailable', 'The verified result is unavailable')
        return path, metadata

    def _update(self, task_id, state, error=None, *, delay=0, result=None):
        with self._db() as db:
            db.execute('UPDATE jobs SET state=?, error_code=?, next_check=?, result=? WHERE task_id=?',
                       (state, error, time.time()+delay, json.dumps(result) if result else None, task_id))
            if state in ('running', 'submitted', 'completed', 'failed', 'unknown'):
                db.execute('UPDATE inputs SET data=NULL WHERE task_id=?', (task_id,))

    def _next(self, statement, *, waiting=False):
        order = 'created, task_id' if waiting else 'next_check, created, task_id'
        with self._db() as db:
            return db.execute('SELECT * FROM jobs WHERE ' + statement + ' ORDER BY ' + order + ' LIMIT 1',
                              (time.time(),)).fetchone()

    def _dispatch(self, row, slot):
        task_id = row['task_id']
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            claimed = db.execute("UPDATE jobs SET state='dispatching', error_code=NULL WHERE task_id=? AND state='queued'",
                                 (task_id,)).rowcount
            if not claimed:
                return
            inputs = {item['name']: item['data'] for item in
                      db.execute('SELECT name, data FROM inputs WHERE task_id=?', (task_id,))}
        try:
            runner = self.runners[row['workflow']]
            if row['version'] not in getattr(runner, 'compatible_versions', (runner.version,)):
                self._update(task_id, 'queued', 'workflow_version_unavailable', delay=30)
                return
            payload = json.loads(row['payload'])
            self._check_admission(runner, payload)
            runner.start(row, payload, inputs, slot)
        except BackendBusy:
            self._update(task_id, 'queued', 'gpu_busy')
        except BackendUnavailable:
            self._update(task_id, 'queued', 'backend_unavailable')
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            self._update(task_id, 'failed', 'workflow_unavailable')

    def _observe(self, row):
        task_id = row['task_id']
        try:
            runner = self.runners[row['workflow']]
            receipt = runner.status(task_id)
            state = receipt['state']
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            self._update(task_id, 'unknown', 'backend_status_unavailable', delay=5)
            return
        if state == 'collecting':
            try:
                result = runner.result(task_id, receipt)
            except ValueError:
                self._update(task_id, 'failed', 'result_invalid')
            except (OSError, RuntimeError, KeyError, TypeError):
                self._update(task_id, 'collecting', 'output_unavailable', delay=5)
            else:
                self._update(task_id, 'completed', result=result)
        elif state == 'staged':
            self._update(task_id, 'dispatching', delay=1)
        else:
            self._update(task_id, state, receipt.get('error_code'), delay=5 if state == 'unknown' else 1)

    def tick(self, image_jobs):
        image_jobs.tick(pending=False)
        observing = self._next("state IN ('dispatching','submitted','running','collecting','unknown') AND next_check<=?")
        if observing is not None:
            self._observe(observing)
        native = self._next("state='queued' AND next_check<=?", waiting=True)
        image = image_jobs.next_job(pending=True)
        if native is not None and (image is None or native['created'] <= image['created']):
            with gpu_slot(self.slot) as slot:
                if slot is not None:
                    self._dispatch(native, slot)
            return
        if image is not None:
            with gpu_slot(self.slot, shared=True) as slot:
                if slot is not None:
                    image_jobs.tick(pending=True)
