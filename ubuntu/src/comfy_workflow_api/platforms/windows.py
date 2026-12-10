"""Use an already running local ComfyUI; this adapter never starts or stops it."""
from contextlib import contextmanager, nullcontext
from urllib.parse import urlsplit
from ..backend import BackendUnavailable


def listener_identity(port):
    """Identify loopback/wildcard TCP4 listener by PID and Windows process creation time."""
    import ctypes as c
    from ctypes import wintypes as w
    import socket
    import struct
    table = c.WinDLL('iphlpapi').GetExtendedTcpTable
    table.argtypes = [c.c_void_p, c.POINTER(w.DWORD), w.BOOL, w.ULONG, c.c_int, w.ULONG]
    table.restype = w.DWORD
    size = w.DWORD()
    if table(None, c.byref(size), False, socket.AF_INET, 3, 0) != 122:
        return None
    for _ in range(3):
        buf = c.create_string_buffer(size.value)
        result = table(buf, c.byref(size), False, socket.AF_INET, 3, 0)
        if result != 122:
            break
    if result:
        return None
    pids = {pid for state, addr, lport, _, _, pid in struct.iter_unpack('<6I', buf.raw[4:4+24*struct.unpack_from('<I',buf)[0]])
            if state == 2 and addr in (0, 0x0100007f) and socket.ntohs(lport & 65535) == port}
    if len(pids) != 1:
        return None
    pid = pids.pop()
    dll = c.WinDLL('kernel32', use_last_error=True)
    dll.OpenProcess.argtypes, dll.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    dll.GetProcessTimes.argtypes = [w.HANDLE] + [c.POINTER(w.FILETIME)] * 4
    dll.CloseHandle.argtypes = [w.HANDLE]
    handle = dll.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [w.FILETIME() for _ in range(4)]
        if dll.GetProcessTimes(handle, *(c.byref(t) for t in times)):
            started = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return f'windows:{pid}:{started}'
    finally:
        dll.CloseHandle(handle)
    return None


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
        self.backend = backend
        url = urlsplit(backend.client.base_url)
        if url.scheme != 'http' or url.hostname not in ('localhost', '127.0.0.1'):
            raise ValueError('Windows adapter requires a local IPv4 ComfyUI endpoint')
        self.port = url.port or 80

    def instance(self):
        return listener_identity(self.port)

    def require_ready(self, check):
        try:
            ok = check() if check is not None else (self.instance() and
                 self.backend.client.request('/system_stats', timeout=3).get('system') is not None)
        except (ValueError, OSError, RuntimeError) as exc:
            raise BackendUnavailable('Existing ComfyUI endpoint is not ready') from exc
        if not ok:
            raise BackendUnavailable('Start the existing Windows ComfyUI; Bridge does not manage it')

    def admission_ready(self, instance, check):
        return bool(instance and instance == self.instance() and (check is None or check()))

    @contextmanager
    def submitting(self, task_id, readiness):
        instance = self.instance()
        if not instance or (readiness and not readiness(instance)):
            raise BackendUnavailable('ComfyUI listener is absent or has changed')
        yield instance

    def accepting(self, task_id):
        return nullcontext()

    fetching = accepting

    def protect_prompt(self, kind, task_id, prompt_id, instance):
        pass  # Linux thermal watchdog not available on Windows.

    def ticket(self, task_id, *, remove=False):
        pass  # Windows sleep policy belongs to the host.

    def retired(self, instance):
        current = self.instance() if instance else None
        return {'service_instance_id': instance} if current is not None and current != instance else None

    def invalidate(self, state, reason):
        return None  # Never restart or reconfigure externally managed ComfyUI.
