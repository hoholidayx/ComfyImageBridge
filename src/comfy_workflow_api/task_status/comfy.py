"""Map events for bound Bridge prompts. A broken observation stream never resubmits work."""
from contextlib import closing, contextmanager
import json
import logging
import sqlite3
from threading import Event, Thread
import time
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import uuid4

from . import Observation, Progress
from .estimates import StepRate
from .store import bind, publish
from ..storage import is_job_id, read_json, write_json


LOG = logging.getLogger(__name__)
_NODE_PHASE = {
    'UNETLoader': 'loading_model', 'CLIPLoader': 'loading_model', 'VAELoader': 'loading_model',
    'ComfyBridgeTextEncodeQwenImage21MIOpen': 'encoding_inputs',
    'TextEncodeQwenImage21': 'encoding_inputs', 'MiniMaxH3ImageConditioning': 'encoding_inputs',
    'MiniMaxH3ReferenceToVideo': 'encoding_inputs', 'LoadImage': 'preparing', 'LoadVideo': 'preparing',
    'LoadAudio': 'preparing', 'KSampler': 'sampling', 'SamplerCustomAdvanced': 'sampling',
    'VAEDecode': 'decoding', 'VAEDecodeAudio': 'decoding', 'DWD Decode': 'decoding',
    'CreateVideo': 'encoding_video',
    'SaveVideo': 'saving', 'SaveImage': 'saving', 'SaveImageAdvanced': 'saving',
}


def register(database, task, prompt, instance, graph, *, client_id):
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=rw', uri=True, timeout=.25)) as db, db:
            if not client_id or not instance:
                # Preparation time is still known when only queue/history observation is available.
                db.execute('UPDATE task_observations SET submitted_at=? WHERE task_id=? AND ended IS NULL',
                           (time.time(), task))
                return None
            nodes = {str(key): _NODE_PHASE.get(node['class_type'], 'running') for key, node in graph.items()}
            bound = bind(db, task, prompt, instance, client_id, nodes)
        return client_id if bound else None
    except sqlite3.Error:
        LOG.warning('Progress binding unavailable; using job reconciliation')
        return None


class PromptEvents:
    def __init__(self, nodes):
        self.nodes = nodes
        self.node = None
        self.executing_node = None
        self.rate = StepRate()

    def observe(self, kind, data, when, monotonic):
        if kind == 'execution_start':
            return Observation('running', when)
        if kind == 'execution_success':
            return Observation('collecting', when)
        node = data.get('node')
        if not isinstance(node, (int, str)) or str(node) not in self.nodes:
            return None
        node = str(node)
        if kind == 'executing':
            self.executing_node = node
        elif self.executing_node is not None and self.executing_node != node:
            return None
        if node != self.node or kind == 'executing':
            self.node = node
            self.rate = StepRate()
        phase = self.nodes[node]
        progress = eta = None
        if kind == 'progress':
            progress = Progress.measured('step' if phase == 'sampling' else 'unit', data.get('value'), data.get('max'))
            if progress is None:
                return None
            if phase == 'sampling' and progress.total is not None:
                eta = self.rate.measure(progress.current, progress.total, monotonic)
        return Observation(phase, when, progress, eta)


class ComfyEvents:
    """One lazy socket per worker. Persist only the latest observation, never node inputs or previews."""
    def __init__(self, base_url, data, databases, current_instance):
        identity_file = data / 'bridge-worker/progress-client.json'
        try:
            client_id = read_json(identity_file)
        except (FileNotFoundError, ValueError):
            client_id = None
        if not is_job_id(client_id):
            client_id = str(uuid4())
            write_json(identity_file, client_id)
        self.client_id = client_id
        parsed = urlsplit(base_url)
        self.url = urlunsplit(('wss' if parsed.scheme == 'https' else 'ws', parsed.netloc,
                               parsed.path.rstrip('/') + '/ws', urlencode({'clientId': client_id}), ''))
        self.databases = databases
        self.current_instance = current_instance
        self.demand = Event()
        self.connected = Event()
        self.stopping = Event()
        self.routes = {}
        self.pending = {}
        self.written = {}

    def arm(self):
        self.demand.set()
        self.connected.wait(.25)
        return self.client_id

    def _locate(self, prompt, instance):
        if prompt not in self.routes:
            for path in self.databases:
                with closing(sqlite3.connect(path, timeout=.25)) as db:
                    row = db.execute("""SELECT task_id,nodes FROM task_observations
                        WHERE prompt_id=? AND instance=? AND client_id=? AND ended IS NULL""",
                                     (prompt, instance, self.client_id)).fetchone()
                if row:
                    self.routes[prompt] = (path, row[0], PromptEvents(json.loads(row[1])))
                    break
        return self.routes.get(prompt)

    def _flush(self, instance, now):
        for prompt, (observation, force) in list(self.pending.items()):
            if not force and now-self.written.get(prompt, -2) < 1:
                continue
            path, task, _ = self.routes[prompt]
            with closing(sqlite3.connect(path, timeout=.25)) as db, db:
                updated = publish(db, task, observation, binding=(prompt, instance, self.client_id),
                                  executing=observation.phase != 'collecting')
            self.pending.pop(prompt)
            if updated:
                self.written[prompt] = now
            else:
                self.routes.pop(prompt, None)
                self.written.pop(prompt, None)

    def _receive(self, raw, instance):
        if not isinstance(raw, str):
            return  # binary previews never enter the observation store
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if not isinstance(message, dict) or not isinstance(message.get('data'), dict):
            return
        kind, data = message.get('type'), message['data']
        prompt = data.get('prompt_id')
        if kind not in ('executing', 'progress', 'execution_start', 'execution_success') or not is_job_id(prompt):
            return
        route = self._locate(prompt, instance)
        if route:
            events = route[2]
            previous_node = events.node
            at = time.monotonic()
            observed = events.observe(kind, data, time.time(), at)
            if observed:
                self.pending[prompt] = observed, kind != 'progress' or previous_node != events.node
                self._flush(instance, at)

    def _active(self, instance):
        prompts = set()
        preparing = False
        for path in self.databases:
            with closing(sqlite3.connect(path, timeout=.25)) as db:
                # A large upload can outlast the idle window before its prompt is registered.
                if db.execute("SELECT 1 FROM jobs WHERE state IN ('dispatching','submitting') LIMIT 1").fetchone():
                    preparing = True
                prompts.update(r[0] for r in db.execute("""SELECT o.prompt_id FROM task_observations o
                    JOIN jobs j ON j.task_id=o.task_id WHERE o.client_id=? AND o.instance=? AND o.ended IS NULL
                    AND j.state IN ('submitting','dispatching','submitted','queued','running','unknown','submission_uncertain')""",
                    (self.client_id, instance)))
        for prompt in self.routes.keys() - prompts:
            self.routes.pop(prompt)
            self.pending.pop(prompt, None)
            self.written.pop(prompt, None)
        return preparing or bool(prompts)

    def _disconnect(self):
        self.connected.clear()
        self.pending.clear()
        self.routes.clear()
        self.written.clear()
        for path in self.databases:
            try:
                with closing(sqlite3.connect(path, timeout=.25)) as db, db:
                    db.execute('UPDATE task_observations SET event=NULL WHERE client_id=? AND event IS NOT NULL',
                               (self.client_id,))
            except sqlite3.OperationalError:
                LOG.warning('Progress snapshot unavailable at disconnect; last observation will age out')

    def _listen(self, instance):
        from websockets.sync.client import connect
        with connect(self.url, proxy=None, open_timeout=1, close_timeout=.3, max_size=4*1024**2) as socket:
            self.connected.set()
            last_active = check = time.monotonic()
            while not self.stopping.is_set():
                if self.current_instance() != instance:
                    break
                try:
                    raw = socket.recv(timeout=.25)
                except TimeoutError:
                    raw = None
                if raw is not None:
                    self._receive(raw, instance)
                now = time.monotonic()
                self._flush(instance, now)
                if now-check >= 1:
                    check = now
                    if self.demand.is_set() or self._active(instance):
                        last_active = now
                    self.demand.clear()
                    if now-last_active >= 3:
                        break

    def _run(self):
        from websockets.exceptions import WebSocketException
        delay = .5
        recover_at = 0
        while not self.stopping.is_set():
            try:
                # Dispatches wake this thread. Also recover bindings from surviving Omni children.
                self.demand.wait(max(0, recover_at - time.monotonic()))
                if self.stopping.is_set():
                    break
                requested = self.demand.is_set()
                self.demand.clear()
                instance = self.current_instance()
                if instance and (requested or self._active(instance)):
                    try:
                        self._listen(instance)
                    finally:
                        self._disconnect()
                    delay = .5
                recover_at = time.monotonic() + 5
            except (OSError, ValueError, WebSocketException, sqlite3.Error):
                self.stopping.wait(delay)
                delay = min(delay * 2, 5)
                recover_at = 0

    @contextmanager
    def running(self):
        self._disconnect()  # discard a previous worker's stream observations on recovery
        thread = Thread(target=self._run, name='bridge-comfy-progress')
        thread.start()
        try:
            yield
        finally:
            self.stopping.set()
            self.demand.set()
            thread.join()
