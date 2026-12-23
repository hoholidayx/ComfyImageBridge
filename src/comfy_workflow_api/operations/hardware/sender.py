"""Send durable notifications with a separate, bounded SMTP process."""
from datetime import datetime, timezone
from email.message import EmailMessage
import fcntl
import json
import os
from pathlib import Path
import signal
import smtplib
import ssl
import subprocess
import sys
import threading
import time

from ...storage import now, read_json, write_json
from ..process_identity import identity
from .config import configuration, smtp_configuration
from .events import EventStore
from .status import _matches


def _smtp_error(exc):
    code = getattr(exc, 'smtp_code', None)
    return type(exc).__name__+(f' (SMTP {code})' if isinstance(code, int) else '')


def deliver(root, event_id):
    """Subprocess-only sender. Never print credentials or SMTP server responses."""
    store = EventStore(root)
    try:
        row = store.delivery(event_id)
        if not row or row['sent_at'] is not None:
            return 0
        settings, error = smtp_configuration(root, store.config)
        if not settings:
            store.outcome(event_id, False, error)
            return 1
        payload = json.loads(row['payload'])
        message = EmailMessage()
        message['From'] = settings['from_address']
        message['To'] = ', '.join(settings['to_addresses'])
        if settings['cc_addresses']:
            message['Cc'] = ', '.join(settings['cc_addresses'])
        message['Subject'] = f"[ComfyUI {payload['kind']}] {payload['host']}"
        message['Message-ID'] = f'<{event_id}@myhermes2comfy.local>'
        message['Date'] = datetime.fromtimestamp(row['created'], timezone.utc).strftime('%a, %d %b %Y %H:%M:%S +0000')
        message.set_content(json.dumps({**payload, 'delivery_attempt_at': now()}, ensure_ascii=False, indent=2))
        context = ssl.create_default_context()
        try:
            factory = smtplib.SMTP_SSL if settings['security'] == 'ssl' else smtplib.SMTP
            kwargs = {'host': settings['host'], 'port': settings['port'], 'timeout': 5}
            if settings['security'] == 'ssl':
                kwargs['context'] = context
            with factory(**kwargs) as smtp:
                if settings['security'] == 'starttls':
                    smtp.ehlo()
                    smtp.starttls(context=context)
                    smtp.ehlo()
                if settings['username']:
                    smtp.login(settings['username'], settings['password'])
                recipients = list(dict.fromkeys(settings['to_addresses'] + settings['cc_addresses']))
                refused = smtp.send_message(message, from_addr=settings['from_address'], to_addrs=recipients)
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
            store.outcome(event_id, True)
            return 0
        except Exception as exc:
            store.outcome(event_id, False, _smtp_error(exc))
            return 1
    finally:
        store.close()


class Sender:
    """A small supervisor thread imposes the SMTP process's total deadline."""
    def __init__(self, root):
        self.root = Path(root)
        self.config, self.folder = configuration(root)
        self.stopping = threading.Event()
        self.thread = None
        self.process = None
        self.saved = None
        self.event_id = None
        self.attempts = 0
        self.deadline = None
        self.next_scan = 0

    def start(self):
        self.thread = threading.Thread(target=self.loop, name='smtp-supervisor', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=2)

    def loop(self):
        while not self.stopping.is_set():
            try:
                self.pump()
            except Exception as exc:
                print(f'hardware-monitor: SMTP supervisor {_smtp_error(exc)}', file=sys.stderr, flush=True)
            self.stopping.wait(.2)
        if self.process and self.process.poll() is None and _matches(self.saved):
            os.kill(self.saved['pid'], signal.SIGKILL)
        # Never wait() here: kernel waits must not delay monitor shutdown.

    def pump(self):
        if self.process:
            if self.process.poll() is None:
                if time.monotonic() >= self.deadline:
                    if _matches(self.saved):
                        os.kill(self.saved['pid'], signal.SIGKILL)
                    store = EventStore(self.root)
                    try:
                        store.outcome(self.event_id, False, 'SMTP total deadline exceeded')
                    finally:
                        store.close()
                    self.deadline = float('inf')
                return
            store = EventStore(self.root)
            try:
                row = store.delivery(self.event_id)
                if row and row['sent_at'] is None and row['attempts'] == self.attempts:
                    store.outcome(self.event_id, False, 'SMTP sender exited without a delivery receipt')
            finally:
                store.close()
            self.process = None
            self.saved = None
        if time.monotonic() < self.next_scan:
            return
        self.next_scan = time.monotonic()+1
        private, _ = smtp_configuration(self.root, self.config)
        if not private:
            return
        store = EventStore(self.root)
        try:
            due = store.due()
        finally:
            store.close()
        if not due:
            return
        lock = (self.folder/'sender.lock').open('a')
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._observe_orphan()
                return
            self.event_id = due['id']
            self.attempts = due['attempts']
            command = [sys.executable, '-m', 'comfy_workflow_api.operations.hardware.monitor', '--root', str(self.root),
                       '_send', '--event-id', self.event_id]
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(lock.fileno(),))
            self.saved = identity(self.process.pid)
            self.deadline = time.monotonic()+15
            write_json(self.folder/'sender.json', {'process': self.saved, 'event_id': self.event_id,
                       'attempts': self.attempts, 'deadline_monotonic': self.deadline, 'timed_out': False})
        finally:
            # The child holds the same lock description across monitor restarts.
            lock.close()

    def _observe_orphan(self):
        try:
            saved = read_json(self.folder/'sender.json')
        except (OSError, ValueError):
            return
        if (saved.get('timed_out') or time.monotonic() < saved.get('deadline_monotonic', float('inf'))
                or not _matches(saved.get('process'))):
            return
        os.kill(saved['process']['pid'], signal.SIGKILL)
        store = EventStore(self.root)
        try:
            row = store.delivery(saved.get('event_id'))
            if row and row['sent_at'] is None and row['attempts'] == saved.get('attempts'):
                store.outcome(saved['event_id'], False, 'SMTP total deadline exceeded after monitor restart')
        finally:
            store.close()
        write_json(self.folder/'sender.json', {**saved, 'timed_out': True})
