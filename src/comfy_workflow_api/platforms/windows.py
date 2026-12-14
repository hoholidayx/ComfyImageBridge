"""Windows generation admission and local credential checks."""
from contextlib import contextmanager, nullcontext

from ..backend import BackendUnavailable
from .windows_comfyui import WindowsComfyUI
from .windows_process import listener_identity


def private_token(stream):
    # Read the DACL of the OPEN file, not a separate pathname lookup. Fail closed.
    import msvcrt
    import win32api
    import win32security as sec
    from pywintypes import error
    try:
        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), 8)
        try:
            user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        sd = sec.GetSecurityInfo(msvcrt.get_osfhandle(stream.fileno()), sec.SE_FILE_OBJECT,
                                 sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
        dacl = sd.GetSecurityDescriptorDacl()
        if dacl is None:
            return False
        trusted = {sec.ConvertSidToStringSid(user), 'S-1-5-18', 'S-1-5-32-544'}
        if sec.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner()) not in trusted:
            return False
        for i in range(dacl.GetAceCount()):
            ace = dacl.GetAce(i)
            if ace[0][0] == sec.ACCESS_DENIED_ACE_TYPE:
                continue
            if ace[0][0] != sec.ACCESS_ALLOWED_ACE_TYPE or sec.ConvertSidToStringSid(ace[-1]) not in trusted:
                return False
        return True
    except (error, OSError, ValueError):
        return False


class WindowsGenerationRuntime:
    def __init__(self, backend):
        self.comfy = WindowsComfyUI(backend)

    def instance(self):
        return listener_identity(self.comfy.port)

    def require_ready(self, check):
        self.comfy.ensure()
        if check is not None:
            try:
                ready = check()
            except (OSError, RuntimeError, ValueError) as exc:
                raise BackendUnavailable('ComfyUI readiness check failed') from exc
            if not ready:
                raise BackendUnavailable('ComfyUI failed the requested readiness check')

    def admission_ready(self, instance, check):
        return bool(instance and instance == self.instance() and (check is None or check()))

    @contextmanager
    def submitting(self, task_id, readiness):
        instance = self.comfy.ensure()
        if readiness is not None and not readiness(instance):
            raise BackendUnavailable('ComfyUI listener changed before submission')
        yield instance

    def accepting(self, task_id):
        return nullcontext()

    fetching = accepting

    def protect_prompt(self, kind, task_id, prompt_id, instance):
        if not instance or self.instance() != instance:
            raise BackendUnavailable('ComfyUI listener changed before prompt submission')

    def ticket(self, task_id, *, remove=False):
        pass  # Windows sleep policy belongs to the host.

    def retired(self, instance):
        current = self.instance() if instance else None
        return {'service_instance_id': instance} if current is not None and current != instance else None

    def invalidate(self, state, reason):
        return None
