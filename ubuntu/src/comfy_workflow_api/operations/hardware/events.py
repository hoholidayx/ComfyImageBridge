"""Persist observations, incidents, and the SMTP outbox in one database."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import socket
import sqlite3
import sys
import time
import uuid

from .config import configuration, smtp_configuration


RETRY_SECONDS = (60, 300, 900, 1800, 3600)
SECRET_KEYS = re.compile(r'password|secret|token|credential|authorization', re.I)


def clean(value, secrets=()):
    if isinstance(value, dict):
        return {str(k): '[redacted]' if SECRET_KEYS.search(str(k)) else clean(v, secrets)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, '[redacted]')
        return value[:12000]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return clean(str(value), secrets)


class QueueFull(RuntimeError):
    pass


class EventStore:
    def __init__(self, root):
        self.root = Path(root)
        self.config, self.folder = configuration(root)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder/'monitor.sqlite3'
        self.connection = sqlite3.connect(self.path, timeout=5)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript('''
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS incidents (
                key TEXT PRIMARY KEY, category TEXT NOT NULL, severity TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
                recoveries INTEGER NOT NULL DEFAULT 0, first_at REAL NOT NULL,
                last_fault REAL NOT NULL, last_notice REAL NOT NULL DEFAULT 0,
                details TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id TEXT PRIMARY KEY, created REAL NOT NULL, payload TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL,
                sent_at REAL, last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS kernel_seen (cursor TEXT PRIMARY KEY, seen REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(created,id) WHERE sent_at IS NULL;
        ''')
        self.connection.commit()

    def close(self):
        self.connection.close()

    def state(self, key, default=None):
        row = self.connection.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        return json.loads(row['value']) if row else default

    def set_state(self, key, value):
        self.connection.execute('INSERT OR REPLACE INTO state VALUES (?,?)',
                                (key, json.dumps(clean(value), ensure_ascii=False)))

    def _enqueue(self, kind, details, timestamp=None):
        timestamp = time.time() if timestamp is None else timestamp
        pending = self.connection.execute('SELECT count(*) FROM outbox WHERE sent_at IS NULL').fetchone()[0]
        if pending >= self.config['outbox_limit']:
            self.set_state('queue_error', 'Notification queue is full; a notification could not be queued')
            print('hardware-monitor: notification queue is full', file=sys.stderr, flush=True)
            raise QueueFull('Notification queue is full; inspect local incidents and journal')
        self.set_state('queue_error', None)
        event_id = str(uuid.uuid4())
        payload = {'event_id': event_id, 'kind': kind, 'host': socket.gethostname(),
                   'occurred_at': datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
                   'details': clean(details)}
        self.connection.execute('INSERT INTO outbox(id,created,payload,next_try) VALUES (?,?,?,?)',
                                (event_id, timestamp, json.dumps(payload, ensure_ascii=False), timestamp))
        return event_id

    def enqueue(self, kind, details, timestamp=None):
        with self.connection:
            try:
                result = self._enqueue(kind, details, timestamp)
            except QueueFull:
                # Retain the visible overflow marker even though no event fits.
                self.connection.commit()
                raise
        return result

    def delivery(self, event_id):
        return self.connection.execute('SELECT * FROM outbox WHERE id=?', (event_id,)).fetchone()

    def due(self, timestamp=None):
        timestamp = time.time() if timestamp is None else timestamp
        row = self.connection.execute('SELECT * FROM outbox WHERE sent_at IS NULL ORDER BY created,id LIMIT 1').fetchone()
        return dict(row) if row and row['next_try'] <= timestamp else None

    def outcome(self, event_id, success, error=None, timestamp=None):
        timestamp = time.time() if timestamp is None else timestamp
        with self.connection:
            row = self.connection.execute('SELECT attempts,sent_at FROM outbox WHERE id=?', (event_id,)).fetchone()
            if not row or row['sent_at'] is not None:
                return
            if success:
                self.connection.execute('UPDATE outbox SET sent_at=?,last_error=NULL WHERE id=?', (timestamp, event_id))
                self.set_state('last_delivery', timestamp)
                self.set_state('last_delivery_error', None)
            else:
                attempts = row['attempts']+1
                retry = RETRY_SECONDS[min(attempts-1, len(RETRY_SECONDS)-1)]
                safe = str(error or 'SMTP delivery failed')[:200]
                self.connection.execute('UPDATE outbox SET attempts=?,next_try=?,last_error=? WHERE id=?',
                                        (attempts, timestamp+retry, safe, event_id))
                self.set_state('last_delivery_error', safe)

    def incidents(self):
        return [dict(row) | {'details': json.loads(row['details'])}
                for row in self.connection.execute('SELECT * FROM incidents WHERE active=1 ORDER BY key')]

    def observe(self, cpu, gpu, kernel, timestamp=None):
        """Commit consumed kernel events, incident transitions and mail atomically."""
        timestamp = time.time() if timestamp is None else timestamp
        anomalies = _anomalies(cpu, gpu, self.config)
        paused = bool(gpu.get('paused') or gpu.get('status') == 'paused')
        with self.connection:
            latest_kernel = self.state('last_kernel_fault', 0)
            for event in kernel.get('events', []):
                cursor = event.get('cursor')
                if not cursor:
                    continue
                inserted = self.connection.execute('INSERT OR IGNORE INTO kernel_seen VALUES (?,?)', (cursor, timestamp)).rowcount
                if not inserted:
                    continue
                latest_kernel = timestamp
                message = event.get('message', '')
                match = re.search(r'(?:[0-9a-fA-F]{4}:)?[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]', message)
                device = match.group(0) if match else 'system'
                category = 'cpu' if re.search(r'\bMCE\b|Hardware Error|Machine check', message, re.I) else 'gpu'
                key = f'{category}:{device}:kernel'
                existing = anomalies.setdefault(key, {'category': category, 'severity': 'critical',
                                                      'immediate': True, 'events': []})
                existing['events'].append(clean(event))
                existing['events'] = existing['events'][-8:]
            self.set_state('last_kernel_fault', latest_kernel)
            if kernel.get('cursor'):
                self.set_state('kernel_cursor', kernel['cursor'])
                self.set_state('kernel_boot_id', kernel.get('boot_id'))
            rows = {row['key']: dict(row) for row in self.connection.execute('SELECT * FROM incidents')}
            for key, detail in anomalies.items():
                row = rows.get(key)
                failures = (row['failures'] if row else 0)+1
                active = bool(row and row['active'])
                activate = detail.get('immediate') or failures >= self.config['failure_samples']
                notify = activate and (bool(detail.get('events')) or not active or not row['last_notice'] or
                                       row['severity'] != detail['severity'] or
                                       timestamp-row['last_notice'] >= self.config['reminder_seconds'])
                last_notice = row['last_notice'] if row else 0
                if notify:
                    try:
                        self._enqueue('fault' if detail.get('events') or not active or not last_notice else 'reminder',
                                      {'incident': key, **detail}, timestamp)
                        last_notice = timestamp
                    except QueueFull:
                        # Keep the incident and cursor. Retry notification at the next observation.
                        pass
                self.connection.execute('INSERT OR REPLACE INTO incidents VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (key, detail['category'], detail['severity'], int(active or activate), failures, 0,
                     row['first_at'] if row else timestamp, timestamp, last_notice,
                     json.dumps(clean(detail), ensure_ascii=False)))
            for key, row in rows.items():
                if key in anomalies:
                    continue
                if row['category'] == 'gpu' and paused:
                    continue
                if row['active'] and not row['last_notice']:
                    # A one-shot kernel event may already have advanced the
                    # cursor while the outbox was full. Keep its original
                    # details durable and retry the fault before recovery.
                    try:
                        self._enqueue('fault', {'incident': key, **json.loads(row['details'])}, timestamp)
                    except QueueFull:
                        continue
                    self.connection.execute('UPDATE incidents SET last_notice=? WHERE key=?',
                                            (timestamp, key))
                if ((row['category'] == 'gpu' and gpu.get('status') != 'ok') or
                        (row['category'] == 'cpu' and not _cpu_valid(cpu))):
                    # Unknown/error samples interrupt consecutive recovery; a
                    # planned sleep pause above leaves the counter untouched.
                    self.connection.execute('UPDATE incidents SET recoveries=0 WHERE key=?', (key,))
                    if (row['active'] and row['last_notice'] and
                            timestamp-row['last_notice'] >= self.config['reminder_seconds']):
                        # Preserve the original incident's severity while its
                        # category is unreadable and recovery is unconfirmed.
                        try:
                            self._enqueue('reminder', {'incident': key, **json.loads(row['details'])}, timestamp)
                        except QueueFull:
                            pass
                        else:
                            self.connection.execute('UPDATE incidents SET last_notice=? WHERE key=?',
                                                    (timestamp, key))
                    continue
                recoveries = row['recoveries']+1
                recovered = recoveries >= self.config['recovery_samples'] and timestamp-latest_kernel >= 45
                active = bool(row['active'])
                if active and recovered:
                    try:
                        self._enqueue('recovery', {'incident': key,
                            'meaning': 'Hardware observations recovered; rendering readiness is separate',
                            'observation': gpu if row['category'] == 'gpu' else cpu}, timestamp)
                    except QueueFull:
                        # Leave active so recovery notification is retried when the queue has room.
                        continue
                    active = False
                self.connection.execute('UPDATE incidents SET active=?,failures=0,recoveries=? WHERE key=?',
                                        (int(active), recoveries, key))
            self.connection.execute('DELETE FROM kernel_seen WHERE seen<?', (timestamp-7*86400,))
            self.connection.execute('DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at<?', (timestamp-30*86400,))
        return self.incidents()


def _cpu_valid(cpu):
    return cpu.get('status') not in ('unknown', 'critical', 'error') and not cpu.get('error')


def _thermal(temperatures, config):
    breaches = []
    for sensor in temperatures or []:
        value, limit = sensor.get('celsius'), sensor.get('critical_celsius')
        if not isinstance(value, (int, float)) or not isinstance(limit, (int, float)):
            continue
        if value >= limit-config['temp_warning_margin']:
            severe = value >= limit-config['temp_critical_margin']
            breaches.append({'label': sensor.get('label'), 'celsius': value,
                             'critical_celsius': limit, 'severity': 'critical' if severe else 'warning'})
    return breaches


def _anomalies(cpu, gpu, config):
    result = {}
    if not _cpu_valid(cpu):
        result['cpu:telemetry'] = {'category': 'cpu', 'severity': 'warning', 'observation': clean(cpu)}
    temperatures = _thermal(cpu.get('temperatures'), config)
    if temperatures:
        critical = any(item['severity'] == 'critical' for item in temperatures)
        result['cpu:thermal'] = {'category': 'cpu', 'severity': 'critical' if critical else 'warning',
                                 'immediate': critical, 'temperatures': temperatures}
    if gpu.get('paused') or gpu.get('status') == 'paused':
        return result
    if gpu.get('status') != 'ok':
        result['gpu:telemetry'] = {'category': 'gpu', 'severity': 'critical' if gpu.get('status') == 'critical' else 'warning',
                                   'immediate': gpu.get('status') == 'critical', 'observation': clean(gpu)}
    if gpu.get('rocm_error') and gpu.get('status') == 'ok':
        result['gpu:rocm_smi'] = {'category': 'gpu', 'severity': 'warning',
            'meaning': 'ROCm monitoring source is unavailable; independent GPU observations remain readable',
            'observation': clean(gpu)}
    for device in gpu.get('gpus', []):
        temperatures = _thermal(device.get('temperatures'), config)
        if temperatures:
            critical = any(item['severity'] == 'critical' for item in temperatures)
            result[f"gpu:{device.get('pci', 'unknown')}:thermal"] = {
                'category': 'gpu', 'severity': 'critical' if critical else 'warning',
                'immediate': critical, 'pci': device.get('pci'), 'temperatures': temperatures}
    return result


def queue_event(root, kind, details):
    """Persist a notification; safe to call while SMTP or networking is offline."""
    private, _ = smtp_configuration(root)
    secrets = [private.get('password', '')] if private else []
    store = EventStore(root)
    try:
        return store.enqueue(str(kind), clean(details, secrets))
    finally:
        store.close()


def read_backlog(folder):
    path = folder/'monitor.sqlite3'
    if not path.is_file():
        return {'pending': 0, 'last_error': None, 'last_delivery_at': None, 'incidents': []}
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=.2)) as db:
            db.row_factory = sqlite3.Row
            pending = db.execute('SELECT count(*),min(created) FROM outbox WHERE sent_at IS NULL').fetchone()
            state = {row['key']: json.loads(row['value']) for row in db.execute('SELECT * FROM state')}
            incidents = [dict(row) | {'details': json.loads(row['details'])}
                         for row in db.execute('SELECT * FROM incidents WHERE active=1 ORDER BY key')]
            return {'pending': pending[0], 'oldest_pending_at': pending[1],
                    'last_error': state.get('queue_error') or state.get('last_delivery_error'),
                    'last_delivery_at': state.get('last_delivery'), 'incidents': incidents}
    except (sqlite3.Error, OSError, ValueError):
        return {'pending': None, 'last_error': 'Notification database is unavailable', 'incidents': []}
