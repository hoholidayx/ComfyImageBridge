"""POSIX adapter. Linux service modules are loaded only by their consumers."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

requires_pci = True
supports_av = True
edit_encoder = None


def runtime(backend):
    from ..operations.runtime import UbuntuGenerationRuntime
    return UbuntuGenerationRuntime(backend)


def gateway():
    from ..gateway.bootstrap import create_managed_app, main
    return create_managed_app, main


def private_token(stream):
    info = os.fstat(stream.fileno())
    return not (info.st_mode & 0o077) and info.st_uid == os.geteuid()


def service_paths(root, settings, resolve_path):
    service = settings.get('service', {})
    comfy = resolve_path(service.get('comfy_dir', '~/workspace/ComfyUI'), root)
    run = resolve_path(service.get('run_script', 'run_comfyui.sh'), comfy)
    uv = service.get('uv_bin') or os.environ.get('COMFY_UV_BIN') or shutil.which('uv') or '~/.local/bin/uv'
    return comfy, run, resolve_path(uv, root)


def environment(data):
    from ..operations.environment_monitor import EnvironmentView
    return EnvironmentView(data)


def pci(config):
    return Path('/sys/bus/pci/devices') / config['gpu_pci']


def resources(device):
    from ..operations.hardware.task_resources import TaskResources
    return TaskResources(device)


def comfy_path(path):
    return path


def video_python(api, options):
    from ..settings import service_paths
    return service_paths(api.root, api.settings)[0] / '.venv/bin/python'


def launch(runner, task_id, owner, slot, progress_client_id):
    progress = ['--progress-client-id', progress_client_id] if runner.progress_feed else []
    subprocess.Popen([sys.executable, '-m', type(runner).__module__, '--root', str(runner.api.root), *progress,
                      '--base-url', runner.client.base_url, '--submission-fd', str(slot.fileno()), task_id],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, pass_fds=(slot.fileno(), owner.fileno()))
    return False  # child inherited the receipt lock
