"""Chain ownership lives in the native jobs DB. Every segment ID is its native job ID."""

import json
import time

from ....backend import WorkflowRejected
from ....task_status import store as observations


def install(store):
    with store.transaction() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS motion_chains(
                chain_id TEXT PRIMARY KEY, state TEXT NOT NULL, activity REAL NOT NULL, idle_seconds INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS motion_members(
                task_id TEXT PRIMARY KEY, chain_id TEXT NOT NULL, action TEXT NOT NULL, parent_id TEXT);
            CREATE INDEX IF NOT EXISTS motion_chain_tasks ON motion_members(chain_id);
            CREATE TRIGGER IF NOT EXISTS motion_finish AFTER UPDATE OF state ON jobs
            WHEN NEW.state IN ('completed','failed','cancelled') AND NEW.state != OLD.state
              AND EXISTS (SELECT 1 FROM motion_members WHERE task_id=NEW.task_id)
            BEGIN
                UPDATE motion_chains SET activity=unixepoch(),
                  state=CASE WHEN NEW.state='completed' AND state='finalizing' THEN 'closed' ELSE 'open' END
                  WHERE chain_id=(SELECT chain_id FROM motion_members WHERE task_id=NEW.task_id);
            END;
        """)


def info(db, chain):
    row = db.execute('SELECT * FROM motion_chains WHERE chain_id=?', (chain,)).fetchone()
    if not row:
        raise WorkflowRejected('chain_not_found', 'Unknown motion chain')
    active = db.execute(
        """SELECT 1 FROM motion_members JOIN jobs USING(task_id)
        WHERE chain_id=? AND state NOT IN ('completed','failed','cancelled','expired') LIMIT 1""",
        (chain,),
    ).fetchone()
    expires = row['activity'] + row['idle_seconds'] if not active and row['state'] == 'open' else None
    state = 'expired' if expires and time.time() >= expires else row['state']
    return {'chain_state': state, 'continuation_expires_at': expires}


def check(db, c):
    if c['action'] == 'start':
        return
    chain = c['chain_id']
    status = info(db, chain)
    state = status['chain_state']
    if state != 'open':
        raise WorkflowRejected('chain_' + state, f'Motion chain is {state}')
    final = c['action'] == 'finalize'
    if final and status['continuation_expires_at'] is None:
        raise WorkflowRejected('chain_busy', 'Wait for outstanding segments before finalizing')
    ids = c['segment_ids'] if final else [c['parent_segment_id']]
    previous = None
    for task in ids:
        row = db.execute(
            """SELECT state,payload,parent_id,action FROM jobs JOIN motion_members USING(task_id)
            WHERE task_id=? AND chain_id=?""",
            (task, chain),
        ).fetchone()
        if not row or row['action'] == 'finalize':
            raise WorkflowRejected('segment_not_found', 'Segment does not belong to this chain')
        if row['state'] != 'completed':
            raise WorkflowRejected('segment_unavailable', 'Select a completed segment')
        last = json.loads(row['payload'])['continuation'].get('last_clip', False)
        if final and (previous != row['parent_id'] or last != (task == ids[-1])):
            raise WorkflowRejected('invalid_segment_path', 'Select one path from the first segment to a last_clip')
        if not final and last:
            raise WorkflowRejected('terminal_segment', 'Choose a non-terminal parent to retry the ending')
        previous = task


def bind(db, task, payload, idle_seconds):
    """Called inside the same writer transaction as native admission, before the job becomes visible."""
    c = payload['continuation']
    chain = c['chain_id']
    check(db, c)
    now = time.time()
    final = c['action'] == 'finalize'
    if c['action'] == 'start':
        db.execute("INSERT INTO motion_chains VALUES(?,'open',?,?)", (chain, now, idle_seconds))
    else:
        db.execute(
            'UPDATE motion_chains SET activity=?, state=? WHERE chain_id=?',
            (now, 'finalizing' if final else 'open', chain),
        )
    db.execute(
        'INSERT INTO motion_members VALUES(?,?,?,?)', (task, chain, c['action'], c.get('parent_segment_id'))
    )
    if final:
        # A collecting job survives restarts without ever entering the GPU dispatcher.
        db.execute("UPDATE jobs SET state='collecting' WHERE task_id=?", (task,))
        observations.observe(db, task, phase='verifying', started=now)
