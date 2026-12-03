"""OS and hardware stand-ins for the disposable MCP wire tests (never installed in src)."""
import json
import os
from pathlib import Path
import time


def install(root):
    """Both MCP frontends still use the real worker, stores, executor and dispatchers."""
    from comfy_workflow_api.operations import environment_monitor, process_identity
    from comfy_workflow_api.operations.bridge.worker_control import WorkerControl
    from comfy_workflow_api.operations.comfyui import auto_start, readiness
    from comfy_workflow_api.operations.power import gate, guard
    from comfy_workflow_api.storage import write_json

    root = Path(root).resolve()
    if not (root / 'isolated-mcp-test').is_file() or os.environ.get('COMFY_BRIDGE_CONFIG') != str(root / 'settings.toml'):
        raise RuntimeError('This fixture may only be loaded in a disposable checkout')

    # The unittest explicitly owns/starts/waits for this subprocess. No pidfd,
    # system service, SSH server, host-wide locks or wake hooks are involved.
    def record(self, phase):
        assert self.root == root
        write_json(self.state_file, {'phase': phase, 'process': identity(os.getpid())})

    def ready(self):
        try:
            return json.loads(self.state_file.read_text())['phase'] == 'running'
        except FileNotFoundError:
            return False

    def identity(pid):
        return {'pid': pid, 'uid': os.getuid(), 'start_ticks': '1', 'boot_id': 'fixture',
                'command': ['test-worker']}

    WorkerControl.connect = lambda self: None
    WorkerControl.record = record
    WorkerControl.ready = ready
    WorkerControl.tts_ready = ready
    process_identity.identity = guard.identity = identity
    gate.boot_id = lambda: 'fixture'

    # A worker with auto-start ENABLED sees a confirmed stopped Comfy and an
    # idle available GPU. If CPU demand leaks into its real startup policy,
    # record the would-be start, without ever launching anything on the host.
    readiness.observe = lambda *_: {
        'service_instance_id': None, 'recorded_phase': None, 'owned_process_running': False,
        'processes_exited': True, 'listeners': [], 'http_healthy': False, 'owned_listener': False,
        'ready': False, 'queue_known': False, 'queue': None,
    }
    environment_monitor.gpu_probe = lambda *_a, **_kw: {
        'target': {'pci': '0000:03:00.0', 'utilization_percent': 0, 'kfd_present': True}, 'clients': [],
    }
    environment_monitor.memory = lambda: {'available_bytes': 8 * 1024**3}
    environment_monitor.ACTIVE_SECONDS = .18
    environment_monitor.IDLE_SECONDS = .2
    auto_start.request_start = lambda *_a, **_kw: (root / 'unexpected-comfy-start').touch()

    if (root / 'simulate-os-inhibitor').exists():
        # The test owns the OS inhibitor stand-in process. Keep the production
        # hold/leases, resume fencing, persistent demand, detached guard loop
        # and idle grace intact; only systemd/DBus and Comfy HTTP are absent.
        guard.policy_for = lambda api: 'logind'

        def wait_inhibitor(api, *, policy):
            (root / 'inhibitor-requested').touch()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                current = guard.state(api)
                if current.get('ready') and current.get('phase') == 'watching':
                    return current
                time.sleep(.02)
            raise RuntimeError('Disposable inhibitor did not start')

        class DisconnectedComfy:
            def __init__(self, base_url, **_kwargs):
                self.base_url = base_url
            def request(self, path):
                assert path == '/queue'
                raise ConnectionRefusedError('Disconnected fixture Comfy')

        guard.start = wait_inhibitor
        guard.Client = DisconnectedComfy

    # The main dispatcher is made unavailable for the isolation case only.
    # TTS submitted while it is blocked must reach the independent executor.
    from comfy_workflow_api.gateway import dispatch
    original = dispatch.dispatch_tick
    def controlled_dispatch(images, native):
        if (root / 'hold-image-dispatch').exists():
            (root / 'image-dispatch-held').touch()
            cutoff = time.monotonic() + 25
            while (root / 'hold-image-dispatch').exists() and time.monotonic() < cutoff:
                time.sleep(.04)
        original(images, native)
    dispatch.dispatch_tick = controlled_dispatch


def fake_audio_main():
    """A deterministic, bounded audio.cpp fixture, not a speech model."""
    import hashlib
    import stat
    import sys
    import wave

    root = Path(sys.argv[0]).resolve().parent
    assert (root / 'isolated-mcp-test').is_file()
    argv = sys.argv[1:]
    def arg(name):
        return argv[argv.index(name) + 1]
    assert arg('--backend') == 'cpu'
    assert int(arg('--threads')) == 4
    assert arg('--task') == 'tts'
    assert arg('--family') == 'breeze_tts'
    seq = Path(arg('--request-sequence'))
    assert stat.S_IMODE(seq.stat().st_mode) & 0o077 == 0
    request = json.loads(seq.read_text())
    [item] = request['requests']
    # Never print/record the text or feed secrets through the process table.
    assert item['text'] and item['text'] not in argv and item['options']['instruct'] not in argv
    (root / 'renders').mkdir(exist_ok=True)
    # Use a per-invocation marker, so a duplicate generated for a stable UUID is visible.
    marker = root / 'renders' / str(os.getpid())
    marker.write_text(hashlib.sha256(item['text'].encode()).hexdigest())
    timeout = time.monotonic() + 20
    while not (root / 'allow-render').exists():
        if time.monotonic() >= timeout:
            raise TimeoutError('fixture release not received')
        time.sleep(.04)
    out = Path(arg('--out-dir')) / (item['id'] + '.wav')
    with wave.open(str(out), 'wb') as wav:
        wav.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        wav.writeframes(b'\x10\x00' * 1200)


def simulated_inhibitor():
    """Stand in for the OS broker, but run the real detached watcher/idle timer."""
    from comfy_workflow_api.backend import BackendContext
    from comfy_workflow_api.operations.power import guard
    from comfy_workflow_api.storage import write_json

    root = Path(os.environ['COMFY_BRIDGE_CONFIG']).resolve().parent
    assert (root / 'isolated-mcp-test').is_file()
    deadline = time.monotonic() + 20
    while not (root / 'inhibitor-requested').exists():
        if time.monotonic() >= deadline:
            raise TimeoutError('No test inhibitor requested')
        time.sleep(.02)
    api = BackendContext(root, 'http://127.0.0.1:1')
    token = 'disposable-inhibitor'
    with guard.control(api):
        write_json(guard.home(api) / 'state.json', {
            'supervisor': guard.identity(os.getpid()), 'token': token, 'driver': 'logind',
            'phase': 'starting', 'base_url': api.client.base_url, 'ready': False,
        })
    guard.worker(api, token)


if __name__ == '__main__':
    simulated_inhibitor()
