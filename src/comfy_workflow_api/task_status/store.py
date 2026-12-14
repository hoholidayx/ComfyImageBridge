"""Additive tables in each job database. Lifecycle writes use the owning job transaction."""
import json
import time


def install(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS task_observations (
            task_id TEXT PRIMARY KEY, context TEXT, cohort TEXT, observed REAL, started REAL, ended REAL,
            phase TEXT, reason TEXT, dispatch_at REAL, submitted_at REAL, prompt_id TEXT,
            instance TEXT, client_id TEXT, nodes TEXT, event TEXT, event_at REAL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS observation_prompt ON task_observations(prompt_id)
            WHERE prompt_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS observation_client ON task_observations(client_id,instance)
            WHERE client_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS duration_samples (
            task_id TEXT PRIMARY KEY, cohort TEXT NOT NULL, seconds REAL NOT NULL, preparation REAL, ended REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS sample_cohort ON duration_samples(cohort, ended DESC);
        CREATE TRIGGER IF NOT EXISTS expire_observation AFTER UPDATE OF state ON jobs
            WHEN NEW.state='expired' BEGIN
            DELETE FROM task_observations WHERE task_id=NEW.task_id;
        END;
    """)


def accept(db, task, context, grouping, now):
    db.execute('INSERT INTO task_observations(task_id,context,cohort,observed) VALUES(?,?,?,?)',
               (task, json.dumps(context), json.dumps(grouping, sort_keys=True) if grouping is not None else None, now))


def observe(db, task, *, phase=None, reason=None, started=None, observed=None):
    # Legacy active jobs acquire timestamps from their first real observation.
    db.execute("""INSERT INTO task_observations(task_id,observed,phase,reason,started) VALUES(?,?,?,?,?)
                  ON CONFLICT(task_id) DO UPDATE SET observed=max(coalesce(observed,0),excluded.observed),
                  phase=excluded.phase,reason=excluded.reason,started=coalesce(started,excluded.started)""",
               (task, time.time() if observed is None else observed, phase, reason, started))


def bind(db, task, prompt, instance, client_id, nodes):
    bound = db.execute("""UPDATE task_observations SET prompt_id=?,instance=?,client_id=?,nodes=?,event=NULL,event_at=NULL,
                  submitted_at=coalesce(submitted_at,?)
                  WHERE task_id=? AND ended IS NULL""",
                       (prompt, instance, client_id, json.dumps(nodes), time.time(), task)).rowcount
    return bool(bound)


def unconfirmed(db, task, reason):
    # A failed reconciliation is not evidence that execution continued through that interval.
    db.execute('UPDATE task_observations SET phase=NULL,reason=?,event=NULL WHERE task_id=?', (reason, task))


def publish(db, task, observation, *, binding=None, executing=False):
    """Apply a normalized provider report only within the active attempt's lifecycle."""
    sql = """UPDATE task_observations SET event=?,event_at=?,started=coalesce(started,?),
             observed=max(coalesce(observed,0),?) WHERE task_id=? AND ended IS NULL AND phase IS NULL
             AND (event_at IS NULL OR event_at<=?) AND EXISTS (SELECT 1 FROM jobs WHERE task_id=?
             AND state IN ('submitting','submitted','dispatching','queued','running'))"""
    at = observation.observed
    args = (json.dumps(observation.record()), at, at if executing else None, at, task, at, task)
    if binding is not None:
        sql += ' AND prompt_id=? AND instance=? AND client_id=?'
        args += binding
    updated = bool(db.execute(sql, args).rowcount)
    if updated and executing:
        db.execute("""UPDATE jobs SET state='running' WHERE task_id=?
                      AND state IN ('submitting','dispatching','submitted','queued')""", (task,))
    return updated


def finish(db, task, state, ended):
    db.execute("""INSERT INTO task_observations(task_id,observed,ended) VALUES(?,?,?)
                  ON CONFLICT(task_id) DO UPDATE SET observed=excluded.observed,ended=excluded.ended,
                  phase=NULL,reason=NULL,prompt_id=NULL,instance=NULL,client_id=NULL,nodes=NULL,event=NULL""",
               (task, ended, ended))
    if state != 'completed':
        db.execute('DELETE FROM duration_samples WHERE task_id=?', (task,))
        return
    saved = db.execute("""INSERT OR IGNORE INTO duration_samples
                          SELECT task_id,cohort,ended-started,max(0,submitted_at-dispatch_at),ended FROM task_observations
                          WHERE task_id=? AND cohort IS NOT NULL AND ended>started""", (task,)).rowcount
    if saved:
        db.execute("""DELETE FROM duration_samples WHERE rowid IN (
                      SELECT rowid FROM duration_samples ORDER BY ended DESC LIMIT -1 OFFSET 2048)""")


def samples(db, cohort, *, include_preparation=False):
    duration = 'seconds + preparation' if include_preparation else 'seconds'
    return [r[0] for r in db.execute(f'SELECT {duration} FROM duration_samples WHERE cohort=? ORDER BY ended DESC LIMIT 32',
                                     (cohort,)) if r[0] is not None]
