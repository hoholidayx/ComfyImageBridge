"""Project a durable job and its last local observations into one protocol-neutral view."""
from dataclasses import asdict
import json
import time

from . import FRESH_SECONDS, TERMINAL, stamp
from .estimates import age_estimate, historical
from .queues import BRIDGE_WAITING, dispatch_blocker, queued_work
from .store import samples


PHASES = {'pending': 'queued', 'submitted': 'queued', 'dispatching': 'preparing', 'submitting': 'preparing',
          'completed': 'ready', 'submission_uncertain': 'reconciling', 'unknown': 'reconciling'}


def _first(*values):
    return next((value for value in values if value is not None), None)


def _context(kind, row, info):
    context = json.loads(info['context']) if info.get('context') else {'kind': kind}
    if kind == 'speech':
        context.update(profile=row['profile'], lane='cpu')
    if kind == 'video':
        context['workflow'] = row['workflow']
    return context


def _live_event(state, info, environment, now):
    if state not in ('submitting', 'dispatching', 'submitted', 'queued', 'running') or info.get('phase'):
        return None
    if not info.get('event') or not 0 <= now - info['event_at'] <= FRESH_SECONDS:
        return None
    if environment and info.get('instance') and environment.get('service_instance_id') != info['instance']:
        return None
    return json.loads(info['event'])


def _timing(created, started, end, observed, freshness, phase):
    # Total wall time includes an outage. Execution time needs positive evidence.
    confirmed = observed if freshness in ('unknown', 'stale') or phase == 'reconciling' else end
    def duration(start, stop):
        return round(max(0, stop - start), 2) if start is not None and stop is not None else None
    queued_end = started
    if queued_end is None and phase in ('preparing', 'queued', 'waiting_backend', 'cancelled'):
        queued_end = confirmed
    return {'elapsed_seconds': duration(created, end), 'queued_seconds': duration(created, queued_end),
            'running_seconds': duration(started, confirmed)}


def _next_action(row, freshness, phase):
    state = row['state']
    if state in TERMINAL:
        return ('fetch_result' if state == 'completed' else 'stop'), None
    if state == 'submission_uncertain' and row.get('next_check') is None:
        return 'inspect', None
    if phase == 'reconciling' or freshness in ('stale', 'unknown'):
        return 'poll', 10
    return 'poll', 5 if phase in ('queued', 'waiting_backend') else 2


def status_detail(db, row, kind, data, *, environment=None, environment_error=None, include_peer=True, now=None):
    now = time.time() if now is None else now
    environment = environment if isinstance(environment, dict) else {}
    row = dict(row)
    task, state, created = row['task_id'], row['state'], row['created']
    record = db.execute('SELECT * FROM task_observations WHERE task_id=?', (task,)).fetchone()
    info = dict(record) if record else {}
    started = _first(info.get('started'), row.get('started'))
    ended = _first(row.get('ended'), info.get('ended'))
    terminal = state in TERMINAL
    observed = ended if terminal else _first(info.get('observed'), started)
    phase = PHASES.get(state, state)
    reason = row['error_code'] or (environment_error.get('code') if isinstance(environment_error, dict) else None)
    if not terminal:
        reason = reason or info.get('reason')

    if (kind, state) in BRIDGE_WAITING:
        reason = dispatch_blocker(reason, observed, environment)
        observed = max(created, observed or 0, environment.get('confirmed_at') or 0)
        if reason:
            phase = 'waiting_backend'
    event = _live_event(state, info, environment, now)
    if not terminal and phase != 'reconciling':
        phase = event['phase'] if event else info.get('phase') or phase
    freshness = ('final' if terminal else 'unknown' if observed is None else
                 'fresh' if 0 <= now - observed <= FRESH_SECONDS else 'stale')
    timing = _timing(created, started, ended if terminal else now, observed, freshness, phase)
    queue = event.get('queue') if event else None
    prediction = None
    if queue is None and phase in ('queued', 'waiting_backend'):
        queue, prediction = queued_work(db, kind, data, task, state, environment, now, include_peer=include_peer)
    elif queue is None and freshness == 'fresh' and not reason and started is not None and info.get('cohort'):
        prediction = historical(samples(db, info['cohort']), max(0, now-started))

    progress = {**event['progress'], 'observed_at': stamp(event['observed'])} if event and event['progress'] else None
    eta = {'phase': None, 'task': None}
    if freshness == 'fresh' and not reason and phase != 'reconciling':
        eta['task'] = asdict(prediction) if prediction else None
        if event:
            age = now - event['observed']
            eta['phase'] = age_estimate(event['phase_eta'], age)
            eta['task'] = age_estimate(event['task_eta'], age) or eta['task']
    action, poll = _next_action(row, freshness, phase)
    # A provider may report both its queue reason and an explicit remaining-time range.
    reason = reason or (event.get('reason_code') if event else None)
    return {'phase': phase, 'reason_code': reason, 'observed_at': stamp(observed), 'freshness': freshness,
            'timing': timing, 'queue': queue, 'progress': progress, 'eta': eta, 'context': _context(kind, row, info),
            'next_action': action, 'poll_after_seconds': poll}
