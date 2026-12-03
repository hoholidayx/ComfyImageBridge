"""Count work in the dispatch or execution queue without exposing other tasks."""
from contextlib import ExitStack, closing
import sqlite3

from . import Estimate, FRESH_SECONDS
from .estimates import historical
from .store import samples


LANES = {'image': 'image-jobs', 'video': 'gateway'}
BRIDGE_WAITING = {('image', 'pending'), ('video', 'queued')}


def dispatch_blocker(reason, observed, environment):
    """Prefer a newer monitor sample for environment waits, preserving workflow-specific failures."""
    confirmed = environment.get('confirmed_at')
    if (reason in (None, 'backend_unavailable', 'thermal_cooldown', 'external_gpu_busy')
            and confirmed is not None and confirmed >= (observed or 0) and 'startup_blocker' in environment):
        if environment['startup_blocker'] or environment.get('comfy_state') == 'ready':
            return environment['startup_blocker']
    return reason or environment.get('startup_blocker')


def comfy_order(queue):
    """ComfyUI returns a priority heap, whose list order needn't be its dispatch order."""
    if not isinstance(queue, dict):
        return None
    running, pending = queue.get('queue_running'), queue.get('queue_pending')
    if not isinstance(running, list) or not isinstance(pending, list):
        return None
    for row in running + pending:
        if (not isinstance(row, (tuple, list)) or len(row) < 2
                or type(row[0]) not in (int, float) or not isinstance(row[1], str)):
            return None
    return [row[1] for row in running] + [row[1] for row in sorted(pending, key=lambda r: (r[0], r[1]))]


def _active(db, kind):
    condition, prompt, due = {
        'image': ("j.state IN ('pending','submitting','queued','running','submission_uncertain') AND j.next_check IS NOT NULL",
                  'j.prompt_id', 'j.next_check'),
        'video': ("j.state IN ('queued','dispatching','submitted','running','collecting','unknown')",
                  'j.task_id', 'j.next_check'),
        'speech': ("j.state IN ('queued','running')", 'NULL', '0'),
    }[kind]
    sql = f"""SELECT j.task_id,j.rowid AS arrival,j.state,j.created,{prompt} AS prompt,{due} AS due,j.error_code,
              o.cohort,o.started,o.observed,o.reason FROM jobs j
              LEFT JOIN task_observations o ON j.task_id=o.task_id WHERE {condition}"""
    return [dict(row, kind=kind) for row in db.execute(sql)]


def _dispatch_priority(row):
    # dispatch_tick gives native work precedence at the same acceptance timestamp.
    return row['created'], row['kind'] != 'video', row['task_id'] if row['kind'] == 'video' else row['arrival']


def _predecessors(scope, target, rows, snapshot, now):
    """Return (visible count, work to price). Either can be unknown independently."""
    if scope == 'cpu':
        ahead = [r for r in rows if r['task_id'] != target['task_id'] and
                 (r['state'] == 'running' or (r['created'], r['task_id']) < (target['created'], target['task_id']))]
        return len(ahead), ahead

    order = snapshot.get('queue_order')
    by_prompt = {r['prompt']: r for r in rows if r['prompt']}
    if scope == 'comfyui':
        if order is None or target['prompt'] not in order:
            return None, None
        before = order[:order.index(target['prompt'])]
        work = [by_prompt[p] for p in before] if all(p in by_prompt for p in before) else None
        return len(before), work

    if target['due'] > now:
        return None, None
    waiting = [r for r in rows if (r['kind'], r['state']) in BRIDGE_WAITING
               and r['due'] <= now and _dispatch_priority(r) < _dispatch_priority(target)]
    dispatched = [r for r in rows if (r['kind'], r['state']) not in BRIDGE_WAITING]
    in_dispatch = sum(r['state'] in ('submitting', 'dispatching') and r['prompt'] not in (order or ())
                      for r in dispatched)
    count = len(waiting) + in_dispatch
    if order is None or snapshot.get('comfy_state') != 'ready' or any(p not in by_prompt for p in order):
        return count, None
    if any(r['state'] != 'collecting' and r['prompt'] not in order for r in dispatched):
        return count, None
    return count, [by_prompt[p] for p in order] + waiting


def _combined_eta(ahead, target, databases, now, environment):
    low = high = 0
    counts = []
    seen = set()
    for row in [*ahead, target]:
        key = row['kind'], row['task_id']
        if key in seen:
            continue
        seen.add(key)
        prepare = (row['kind'], row['state']) in BRIDGE_WAITING
        reason = row['error_code'] or row['reason']
        if prepare:
            reason = dispatch_blocker(reason, row['observed'], environment)
        if reason or not row['cohort']:
            return None
        started = row['started']
        if started is not None and (row['observed'] is None or not 0 <= now-row['observed'] <= FRESH_SECONDS):
            return None
        durations = samples(databases[row['kind']], row['cohort'], include_preparation=prepare)
        estimate = historical(durations, max(0, now-started) if started is not None else 0)
        if estimate is None:
            return None
        low += estimate.min_seconds
        high += estimate.max_seconds
        counts.append(estimate.sample_count)
    return Estimate(low, high, 'queue_history' if ahead else 'history', min(counts))


def queued_work(db, kind, data, task, state, environment, now, *, include_peer=True):
    """Read the local active rows and the worker's last verified queue snapshot."""
    scope = 'cpu' if kind == 'speech' else 'bridge_gpu' if (kind, state) in BRIDGE_WAITING else 'comfyui'
    queue = {'scope': scope, 'ahead': None}
    rows = _active(db, kind)
    target = next((r for r in rows if r['task_id'] == task), None)
    if target is None:
        return queue, None

    databases = {kind: db}
    snapshot = environment or {}
    confirmed = snapshot.get('confirmed_at')
    if snapshot.get('queue_order') is not None and (confirmed is None or not 0 <= now - confirmed <= FRESH_SECONDS):
        snapshot = {**snapshot, 'queue_order': None}
    with ExitStack() as connections:
        if kind != 'speech' and include_peer:
            peer_kind = 'video' if kind == 'image' else 'image'
            path = data / LANES[peer_kind] / 'jobs.sqlite3'
            if path.exists():
                try:
                    peer = connections.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro',
                                                                              uri=True, timeout=.2)))
                    peer.row_factory = sqlite3.Row
                    peer.execute('BEGIN')
                    rows.extend(_active(peer, peer_kind))
                    databases[peer_kind] = peer
                except sqlite3.OperationalError:
                    # Old or busy peer: Comfy still knows the order for a dispatched prompt.
                    if scope == 'comfyui':
                        queue['ahead'], _ = _predecessors(scope, target, rows, snapshot, now)
                    return queue, None
        queue['ahead'], ahead = _predecessors(scope, target, rows, snapshot, now)
        eta = None
        if ahead is not None and not snapshot.get('startup_blocker'):
            eta = _combined_eta(ahead, target, databases, now, snapshot)
        return queue, eta
