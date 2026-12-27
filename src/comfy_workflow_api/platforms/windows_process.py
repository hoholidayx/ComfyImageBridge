"""Windows process and loopback listener management."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import socket
import struct
import subprocess


@dataclass(frozen=True)
class Process:
    pid: int
    created: int
    image: Path

    @property
    def identity(self):
        return f'windows:{self.pid}:{self.created}'


def process_info(pid):
    """None means the PID is gone or exited. An inaccessible process is an error."""
    dll = ctypes.WinDLL('kernel32', use_last_error=True)
    dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    dll.OpenProcess.restype = wintypes.HANDLE
    dll.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    dll.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    dll.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = dll.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER for a nonexistent PID
            return None
        raise ctypes.WinError(error)
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not dll.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        if times[1].dwHighDateTime or times[1].dwLowDateTime:
            return None
        size = wintypes.DWORD(32768)
        image = ctypes.create_unicode_buffer(size.value)
        if not dll.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        started = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return Process(pid, started, Path(image.value))
    finally:
        dll.CloseHandle(handle)


def listener_process(port):
    table = ctypes.WinDLL('iphlpapi').GetExtendedTcpTable
    table.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                      wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    table.restype = wintypes.DWORD
    size = wintypes.DWORD()
    buf = None
    for _ in range(4):
        error = table(buf, ctypes.byref(size), False, socket.AF_INET, 3, 0)
        if error != 122:  # ERROR_INSUFFICIENT_BUFFER
            break
        buf = ctypes.create_string_buffer(size.value)
    if error or buf is None:
        raise OSError(f'Cannot inspect Windows TCP listeners (Win32 {error})')
    count, = struct.unpack_from('<I', buf)
    rows = struct.iter_unpack('<6I', buf.raw[4:4 + 24 * count])
    pids = {pid for state, address, local, _, _, pid in rows
            if state == 2 and address in (0, 0x0100007f) and socket.ntohs(local & 65535) == port}
    if not pids:
        return None
    if len(pids) != 1:
        raise OSError(f'Ambiguous TCP listener on port {port}')
    process = process_info(pids.pop())
    if process is None:
        raise OSError(f'TCP listener on port {port} changed during inspection')
    return process


def listener_identity(port):
    try:
        process = listener_process(port)
    except OSError:
        return None  # Observation cannot prove instance identity or retirement.
    return process.identity if process else None


def system_exe(name):
    return Path(os.environ['SystemRoot']) / 'System32' / name


@contextmanager
def startup_mutex(python, timeout):
    """Serialize this portable installation across Bridge data dirs and Windows sessions."""
    dll = ctypes.WinDLL('kernel32', use_last_error=True)
    dll.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    dll.CreateMutexW.restype = wintypes.HANDLE
    dll.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    dll.WaitForSingleObject.restype = wintypes.DWORD
    dll.ReleaseMutex.argtypes = dll.CloseHandle.argtypes = [wintypes.HANDLE]
    key = hashlib.sha256(os.fsencode(os.path.normcase(python))).hexdigest()
    handle = dll.CreateMutexW(None, False, 'Global\\ComfyImageBridge.ComfyUI.' + key)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = dll.WaitForSingleObject(handle, min(0xfffffffe, int(timeout * 1000)))
        if result == 258:  # WAIT_TIMEOUT
            raise TimeoutError('Timed out waiting for the other ComfyUI startup')
        if result not in (0, 128):  # acquired, including an abandoned mutex
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            dll.ReleaseMutex(handle)
    finally:
        dll.CloseHandle(handle)


def portable_server_running(python, timeout):
    """Also see manual startups before bind, and servers bound to the wrong port."""
    script = r"""
$ErrorActionPreference = 'Stop'
$imageName = [IO.Path]::GetFileName($env:COMFY_BRIDGE_PORTABLE_PYTHON)
foreach ($p in (Get-CimInstance Win32_Process -Filter ('Name = "{0}"' -f $imageName))) {
    if (!$p.ExecutablePath) { exit 11 }
    if ($p.ExecutablePath -eq $env:COMFY_BRIDGE_PORTABLE_PYTHON) {
        if (!$p.CommandLine) { exit 11 }
        if ($p.CommandLine -match '(?i)(?:^|[\\"/\s])main\.py(?:$|["\s])') { exit 10 }
    }
}
exit 0
"""
    result = subprocess.run(
        [system_exe('WindowsPowerShell/v1.0/powershell.exe'), '-NoProfile', '-NonInteractive', '-Command', script],
        env={**os.environ, 'COMFY_BRIDGE_PORTABLE_PYTHON': str(python)}, timeout=timeout,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode == 11:
        raise PermissionError('Cannot identify a Windows Python process before ComfyUI startup')
    if result.returncode not in (0, 10):
        raise OSError(f'Windows process inventory failed (PowerShell exit {result.returncode})')
    return result.returncode == 10


def launched_server(owner, launcher):
    """Check main.py and the live parent chain (cmd -> venv redirector -> Python)."""
    if launcher == owner:
        return True  # Direct Python argv was checked before CreateProcess.
    script = r"""
$ErrorActionPreference = 'Stop'
$current = [uint32]$env:BRIDGE_LISTENER
for ($i = 0; $i -lt 8; $i++) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId = $current"
    if (!$p) { exit 11 }
    if ($i -eq 0 -and $p.CommandLine -notmatch '(?i)(?:^|[\\"/\s])main\.py(?:$|["\s])') { exit 11 }
    $current = $p.ParentProcessId
    if ($current -eq [uint32]$env:BRIDGE_LAUNCHER) { exit 0 }
}
exit 11
"""
    result = subprocess.run(
        [system_exe('WindowsPowerShell/v1.0/powershell.exe'), '-NoProfile', '-NonInteractive', '-Command', script],
        env={**os.environ, 'BRIDGE_LISTENER': str(owner.pid), 'BRIDGE_LAUNCHER': str(launcher.pid)},
        timeout=5, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0 and process_info(launcher.pid) == launcher


def stop_listener(owner, port):
    """Pin the process before the last identity check. Never terminate by PID or tree."""
    import _winapi
    handle = _winapi.OpenProcess(0x100001, False, owner.pid)  # SYNCHRONIZE | PROCESS_TERMINATE
    try:
        if listener_process(port) != owner:
            raise OSError('ComfyUI listener changed before idle shutdown')
        _winapi.TerminateProcess(handle, 0)
        if _winapi.WaitForSingleObject(handle, 5000) != 0 or listener_process(port) is not None:
            raise OSError('ComfyUI idle shutdown not confirmed')
    finally:
        _winapi.CloseHandle(handle)
