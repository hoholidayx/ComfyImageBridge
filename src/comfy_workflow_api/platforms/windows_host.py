"""Native Bridge host hooks. Keep Windows process APIs out of workflow code."""
requires_pci = False
supports_dwd = True
supports_av = False
edit_encoder = 'ComfyBridgeTextEncodeQwenImage21MIOpen'


def runtime(backend):
    from .windows import WindowsGenerationRuntime
    return WindowsGenerationRuntime(backend)


def gateway_main(argv):
    from .windows_gateway import main
    return main(argv)


def private_token(stream):
    from .windows import private_token
    return private_token(stream)


def service_paths(root, settings, resolve_path):
    service = settings.get('service', {})
    def optional(key):
        return resolve_path(service[key], root) if service.get(key) else None
    return resolve_path(service.get('comfy_dir', 'ComfyUI'), root), optional('run_script'), None


def environment(data):
    return None


def pci(config):
    return None


def resources(device):
    from .windows_omni import NoTaskResources
    return NoTaskResources()


def comfy_path(path):
    return path.replace('\\', '/') if isinstance(path, str) else path


def video_python(api, options):
    options['ffprobe'] = api.settings.get('video', {}).get('ffprobe_path',
                                                        api.settings['omni'].get('ffprobe_path', 'ffprobe.exe'))
    return None


def launch(runner, task_id, owner, slot, progress_client_id):
    from .windows_omni import start_guarded_worker
    start_guarded_worker(runner.worker, task_id, owner, progress_client_id)
    return True  # thread owns the receipt lock
